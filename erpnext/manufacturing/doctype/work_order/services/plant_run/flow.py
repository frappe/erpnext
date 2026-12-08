import math
from collections import defaultdict

import frappe
from frappe.utils import cint, flt, get_datetime, time_diff_in_seconds

from erpnext.manufacturing.doctype.work_order.services.plant_run.plan import RunPlan

JOB_CARD_FIELDS = [
	"name",
	"docstatus",
	"status",
	"is_paused",
	"operation_row_id",
	"workstation",
	"for_quantity",
	"total_completed_qty",
	"manufactured_qty",
	"process_loss_qty",
	"quality_inspection",
	"quality_inspection_template",
	"pending_qty",
	"skip_material_transfer",
	"backflush_from_wip_warehouse",
]
EPSILON = 0.001


class PlantFlow:
	def __init__(self, work_order):
		self.work_order = work_order
		self.plan = RunPlan(work_order)
		self.stages = self.plan.stages
		self.cards = get_job_cards(work_order.name)

	def get_stage(self, idx):
		return self.stages[idx - 1]

	def get_cards(self, idx):
		return self.cards.get(idx, [])

	def get_open_card(self, idx):
		return next((card for card in self.get_cards(idx) if card.docstatus == 0), None)

	def get_made_qty(self, idx):
		return sum(flt(card.manufactured_qty) for card in self.get_cards(idx) if card.docstatus == 1)

	def get_completed_qty(self, idx):
		return sum(
			max(flt(card.manufactured_qty), flt(card.total_completed_qty))
			for card in self.get_cards(idx)
			if card.docstatus == 1
		)

	@property
	def balance_items(self):
		return self.plan.balance_items

	def get_planned_quantities(self, idx):
		return {
			(row.item_code, row.source_warehouse): flt(row.required_qty)
			for row in self.work_order.required_items
			if row.operation_row_id == idx
		}

	def get_inputs(self, idx):
		return [self.get_input(idx, source) for source in self.get_stage(idx).inputs]

	def get_input(self, idx, source):
		warehouse = source.warehouse
		made = self.get_made_qty(source.stage_idx) * source.share
		return frappe._dict(
			source,
			warehouse=warehouse,
			stage_name=self.get_stage(source.stage_idx).stage_name,
			made_qty=flt(made, 3),
			waiting_qty=max(flt(made - self.get_passed_qty(idx, source.item_code, warehouse), 3), 0),
			done_qty=self.get_passed_qty(idx, source.item_code, warehouse, docstatus=1),
		)

	def get_passed_qty(self, idx, item_code, warehouse, docstatus=None):
		return sum(
			flt(row.transferred_qty) + (flt(row.consumed_qty) if takes_from_source(card) else 0)
			for card in self.get_cards(idx)
			if docstatus is None or card.docstatus == docstatus
			for row in card.materials
			if (row.item_code, row.source_warehouse) == (item_code, warehouse)
		)

	def get_earlier_stages(self, idx):
		sequence_id = self.get_stage(idx).sequence_id
		return [row for row in self.stages if row.sequence_id < sequence_id]

	def waits_for_earlier_stages(self, idx):
		return self.plan.skips_semi_finished_goods and bool(self.get_earlier_stages(idx))

	def can_start(self, idx):
		card = self.get_open_card(idx)
		return bool(card) and (self.has_input(idx) or self.has_pending_lot(idx))

	def has_pending_lot(self, idx):
		return any(card.docstatus == 1 and flt(card.pending_qty) > EPSILON for card in self.get_cards(idx))

	def has_input(self, idx):
		if self.waits_for_earlier_stages(idx):
			return flt(self.get_output_limit(idx)) > EPSILON

		inputs = self.get_inputs(idx)
		return not inputs or (
			all(row.made_qty > 0 for row in inputs) and any(row.waiting_qty > EPSILON for row in inputs)
		)

	def is_done(self, idx):
		cards = self.get_cards(idx)
		if not cards or any(card.docstatus == 0 for card in cards):
			return False
		if self.waits_for_earlier_stages(idx):
			earlier = self.get_earlier_stages(idx)
			return all(self.is_done(row.idx) for row in earlier) and not self.has_input(idx)
		return all(self.is_done(row.stage_idx) and row.waiting_qty <= EPSILON for row in self.get_inputs(idx))

	def get_lot_share(self, idx, passed):
		inputs = self.get_inputs(idx)
		if not inputs:
			return 1.0

		planned = sum(self.get_weight(row.item_code, row.qty) for row in inputs)
		lot = sum(
			self.get_weight(row.item_code, passed.get((row.item_code, row.warehouse))) for row in inputs
		)
		return lot / planned if planned else 0

	def get_weight(self, item_code, qty):
		return flt(qty) / (flt(self.plan.weight_factors.get(item_code)) or 1)

	def get_output_limit(self, idx):
		stage = self.get_stage(idx)
		earlier = self.get_earlier_stages(idx)
		if not earlier:
			return None

		limit = min(
			self.get_made_qty(row.idx) * self.get_operation_qty(stage) / self.get_operation_qty(row)
			for row in earlier
		)
		if self.waits_for_earlier_stages(idx):
			return floor_qty(limit - self.get_done_qty(idx))
		return floor_qty(limit - self.get_completed_qty(idx))

	def get_operation_qty(self, stage):
		return flt(self.work_order.qty) if stage.is_packing else flt(stage.output_qty)

	def get_done_share(self, idx):
		done = {(row.item_code, row.warehouse): row.done_qty for row in self.get_inputs(idx)}
		return self.get_lot_share(idx, done) if done else 0

	def get_done_qty(self, idx):
		return sum(
			flt(card.for_quantity) - flt(card.pending_qty)
			for card in self.get_cards(idx)
			if card.docstatus == 1
		)

	def get_planned_output(self, idx, share):
		stage = self.get_stage(idx)
		round_down = math_floor if is_whole_number(stage.count_item) else floor_qty
		total = self.get_operation_qty(stage) * (self.get_done_share(idx) + share)
		planned = round_down(total) - self.get_done_qty(idx)
		limit = self.get_output_limit(idx)
		return round_down(max(planned if limit is None else min(planned, limit), 0))

	def get_closing_qty(self, idx):
		round_up = math_ceil if is_whole_number(self.get_stage(idx).count_item) else ceil_qty
		order = self.work_order
		return round_up(flt(order.qty) - flt(order.produced_qty) - flt(order.process_loss_qty))

	def get_card_share(self, idx, card):
		if takes_from_source(card) and card.docstatus == 0:
			waiting = {(row.item_code, row.warehouse): row.waiting_qty for row in self.get_inputs(idx)}
			return self.get_lot_share(idx, waiting)

		passed = defaultdict(float)
		for row in card.materials:
			passed[(row.item_code, row.source_warehouse)] += flt(row.transferred_qty)
		return self.get_lot_share(idx, passed)


def takes_from_source(card):
	"""A card that skips the transfer consumes from the source warehouse, not from what was moved in."""
	return bool(card.skip_material_transfer and not card.backflush_from_wip_warehouse)


def is_whole_number(item_code):
	uom = frappe.get_cached_value("Item", item_code, "stock_uom")
	return bool(cint(frappe.get_cached_value("UOM", uom, "must_be_whole_number")))


def floor_qty(qty):
	return math.floor(flt(qty) * 1000 + 0.000001) / 1000


def math_floor(qty):
	return math.floor(flt(qty) + 0.000001)


def ceil_qty(qty):
	return math.ceil(flt(qty) * 1000 - 0.000001) / 1000


def math_ceil(qty):
	return math.ceil(flt(qty) - 0.000001)


def get_job_cards(work_order):
	cards = frappe.get_all(
		"Job Card",
		filters={"work_order": work_order, "docstatus": ("<", 2), "is_corrective_job_card": 0},
		fields=JOB_CARD_FIELDS,
		order_by="creation asc",
	)
	names = [card.name for card in cards]
	items = get_child_rows("Job Card Item", names, "items")
	logs = get_child_rows("Job Card Time Log", names, "time_logs")
	stages = defaultdict(list)
	for card in cards:
		card.materials = items.get(card.name, [])
		card.time_logs = logs.get(card.name, [])
		card.update(get_timing(card.time_logs))
		stages[card.operation_row_id].append(card)
	return stages


def get_child_rows(doctype, parents, parentfield):
	rows = defaultdict(list)
	if not parents:
		return rows

	filters = {"parenttype": "Job Card", "parentfield": parentfield, "parent": ("in", parents)}
	for row in frappe.get_all(doctype, filters=filters, fields=["*"], order_by="idx"):
		rows[row.parent].append(row)
	return rows


def get_timing(logs):
	worked, running_since = 0.0, None
	for log in logs:
		if log.to_time:
			worked += time_diff_in_seconds(log.to_time, log.from_time)
		elif log.from_time:
			running_since = get_datetime(log.from_time)
	return {
		"started_at": logs[0].from_time if logs else None,
		"worked_seconds": worked,
		"running_since": running_since,
	}
