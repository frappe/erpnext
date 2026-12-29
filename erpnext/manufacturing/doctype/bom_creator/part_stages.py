# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _, bold
from frappe.utils import cint, flt


class PartStages:
	"""Operations of one BOM in a discrete design, in order, and how its parts map to them."""

	def __init__(self, design, node_id: int, item_code: str | None):
		self.design = design
		self.item_code = item_code
		self.rows = [row for row in design.operations if cint(row.bom_node_id) == node_id]

	@property
	def is_tracked(self) -> bool:
		if not self.rows:
			return False

		return (
			bool(self.design.skip_semi_finished_goods)
			or any(row.output_item for row in self.rows[:-1])
			or any(row.is_subcontracted for row in self.rows)
		)

	@property
	def is_skipped(self) -> bool:
		return self.is_tracked and bool(self.design.skip_semi_finished_goods)

	@property
	def last_index(self) -> int:
		return len(self.rows) - 1

	@property
	def sequences(self) -> list[list[int]]:
		"""Indexes of the operations, grouped with the parallel operations below them."""
		sequences = []
		for index, row in enumerate(self.rows):
			if sequences and cint(row.is_parallel):
				sequences[-1].append(index)
			else:
				sequences.append([index])
		return sequences

	def get_index(self, operation_id) -> int:
		operation_ids = [cint(row.operation_id) for row in self.rows]
		return operation_ids.index(cint(operation_id)) if cint(operation_id) in operation_ids else 0

	def get_output_item(self, index: int) -> str | None:
		if index == self.last_index:
			return self.item_code

		return None if self.is_skipped else self.rows[index].output_item

	def get_output_quantity(self, index: int, quantity: float) -> float:
		if index == self.last_index:
			return quantity

		return (flt(self.rows[index].output_quantity) or 1) * quantity

	def get_bom_operation(self, index: int, quantity: float, stage_bom: str | None) -> dict:
		row = self.rows[index]
		operation = {
			"operation": row.operation,
			"workstation": row.workstation,
			"workstation_type": row.workstation_type,
			"time_in_mins": row.time_in_mins,
			"is_subcontracted": row.is_subcontracted,
			"sequence_id": row.sequence_id,
		}
		if self.is_tracked:
			output_item = self.get_output_item(index)
			operation.update(
				{
					"finished_good": output_item,
					"finished_good_qty": self.get_output_quantity(index, quantity) if output_item else 0,
					"is_final_finished_good": 1 if index == self.last_index else 0,
					"bom_no": stage_bom or "",
				}
			)

		return operation

	def get_material_fields(self, operation_id) -> dict:
		if not self.rows:
			return {}

		index = self.get_index(operation_id)
		if self.is_tracked:
			return {"operation_row_id": index + 1}

		return {"operation": self.rows[index].operation}

	def get_previous_outputs(self, index: int, quantity: float) -> list[dict]:
		"""Outputs of the operations that finish just before this one starts.
		Of a parallel group, only the first operation takes them, so each output is used once."""
		if not self.is_tracked or self.is_skipped:
			return []

		sequences = self.sequences
		position = next(i for i, sequence in enumerate(sequences) if index in sequence)
		previous = sequences[position - 1] if position and sequences[position][0] == index else []
		return [
			{
				"item_code": self.get_output_item(previous_index),
				"qty": self.get_output_quantity(previous_index, quantity),
				"operation_row_id": index + 1,
				"do_not_explode": 1,
				"include_item_in_manufacturing": 1,
			}
			for previous_index in previous
		]

	def get_problems(self, name: str, indexes_with_parts: set[int], items: dict) -> list[str]:
		problems = []
		for index, row in enumerate(self.rows):
			step = _("{0} operation {1} ({2})").format(name, index + 1, row.operation)
			has_materials = index in indexes_with_parts or bool(self.get_previous_outputs(index, 1))
			problems.extend(self.get_operation_problems(step, index, has_materials))
			if row.is_subcontracted:
				problems.extend(self.get_subcontracting_problems(step, index, has_materials, items))

		if len(self.rows) > 1 and len(self.sequences[-1]) > 1:
			problems.append(
				_(
					"{0}: clear Parallel Operation on the last operation. It runs on its own, after all other operations."
				).format(name)
			)

		return problems

	def get_operation_problems(self, step: str, index: int, has_materials: bool) -> list[str]:
		row = self.rows[index]
		problems = []
		if not row.workstation_type and not row.workstation:
			problems.append(_("{0}: set the Workstation Type.").format(step))

		if flt(row.time_in_mins) <= 0:
			problems.append(_("{0}: set the operation time.").format(step))

		makes_item = self.is_tracked and not self.is_skipped
		if makes_item and index != self.last_index and not row.output_item:
			problems.append(_("{0}: choose the item this operation makes.").format(step))

		if makes_item and not has_materials:
			problems.append(_("{0}: add the raw materials it uses.").format(step))

		return problems

	def get_subcontracting_problems(
		self, step: str, index: int, has_materials: bool, items: dict
	) -> list[str]:
		row = self.rows[index]
		output_item = self.get_output_item(index)
		problems = []
		if self.is_skipped and index != self.last_index:
			problems.append(
				_(
					"{0}: with Skip Semi-Finished Goods only the last operation makes an item, so only it can be subcontracted."
				).format(step)
			)

		if not row.service_item:
			problems.append(_("{0}: set the Service Item the subcontractor bills.").format(step))
		elif items.get(row.service_item, {}).get("is_stock_item"):
			problems.append(
				_("{0}: Service Item {1} must be a non-stock item.").format(step, bold(row.service_item))
			)

		if output_item and not items.get(output_item, {}).get("is_sub_contracted_item"):
			problems.append(_("{0}: tick Is Subcontracted Item on item {1}.").format(step, bold(output_item)))

		if not has_materials:
			problems.append(_("{0}: add the raw materials sent to the subcontractor.").format(step))

		return problems


def get_item_flags(item_codes: set[str]) -> dict:
	item_codes = [item_code for item_code in item_codes if item_code]
	if not item_codes:
		return {}

	items = frappe.get_list(
		"Item",
		filters={"name": ("in", item_codes)},
		fields=["name", "is_stock_item", "is_sub_contracted_item"],
	)
	return {item.name: item for item in items}
