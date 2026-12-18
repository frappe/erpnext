# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict
from functools import cached_property

import frappe
from frappe import _, bold
from frappe.utils import cint, flt

from erpnext.manufacturing.doctype.bom_creator.bom_plan import BOMPlan
from erpnext.manufacturing.doctype.bom_creator.part_stages import PartStages, get_item_flags
from erpnext.manufacturing.doctype.bom_creator.secondary_items import SecondaryItems


class PartTreePlan(BOMPlan):
	def __init__(self, design):
		super().__init__(design)
		self.children = defaultdict(list)
		for row in design.items:
			if not row.exclude_from_bom:
				self.children[row.parent_node_id or 0].append(row)

		self.stages = {}

	def get_stages(self, node_id: int) -> PartStages:
		if node_id not in self.stages:
			self.stages[node_id] = PartStages(self.design, node_id, self.get_node_item(node_id))

		return self.stages[node_id]

	def get_used_node_ids(self) -> set[int]:
		node_ids, pending = set(), [0]
		while pending:
			for row in self.children[pending.pop()]:
				node_ids.add(row.node_id)
				pending.append(row.node_id)

		return node_ids

	def get_bom_node_ids(self) -> list[int]:
		return [0, *(node_id for node_id in self.get_used_node_ids() if self.children[node_id])]

	def get_problems(self) -> list[str]:
		problems = []
		if not self.design.item_code:
			problems.append(_("Map the finished good to an item."))

		if not self.children[0]:
			problems.append(_("Add raw materials to the finished good."))

		used = self.get_used_node_ids()
		unmapped = [
			row.part_name or row.part_number
			for row in self.design.items
			if row.node_id in used and not row.item_code
		]
		if unmapped:
			problems.append(_("Map an item to these parts: {0}").format(", ".join(unmapped)))

		problems.extend(self.get_duplicate_problems())
		problems.extend(self.get_assembly_problems(used))
		problems.extend(self.get_cycle_problems(used))
		problems.extend(self.get_operation_problems())
		problems.extend(SecondaryItems(self.design).get_problems(self))
		return problems

	@cached_property
	def item_flags(self) -> dict:
		return get_item_flags(
			{row.service_item for row in self.design.operations}
			| {row.output_item for row in self.design.operations}
			| {self.get_node_item(node_id) for node_id in self.get_bom_node_ids()}
		)

	def get_operation_problems(self) -> list[str]:
		problems = []
		for node_id in self.get_bom_node_ids():
			stages = self.get_stages(node_id)
			indexes = {stages.get_index(part.operation_id) for part, _qty in self.merge_rows(node_id)}
			name = bold(self.get_bom_name(node_id))
			problems.extend(stages.get_problems(name, indexes, self.item_flags))

		return problems

	def get_bom_name(self, node_id: int) -> str:
		if not node_id:
			return self.design.design_name or self.design.item_code

		return self.parts[node_id].part_name or self.parts[node_id].part_number

	def get_duplicate_problems(self) -> list[str]:
		problems = []
		for siblings in self.children.values():
			seen = {}
			for row in siblings:
				if not row.item_code:
					continue

				other = seen.setdefault(row.item_code, row)
				if other is not row and (self.children[row.node_id] or self.children[other.node_id]):
					problems.append(
						_("Parts {0} and {1} in the same assembly are mapped to item {2}.").format(
							bold(other.part_name), bold(row.part_name), bold(row.item_code)
						)
					)

		return problems

	def get_assembly_problems(self, used: set[int]) -> list[str]:
		problems, assemblies = [], {}
		for row in self.design.items:
			if row.node_id not in used or not row.item_code or not self.children[row.node_id]:
				continue

			materials = sorted(
				(part.item_code or "", part.uom or "", flt(qty)) for part, qty in self.merge_rows(row.node_id)
			)
			other, other_materials = assemblies.setdefault(row.item_code, (row, materials))
			if other is row:
				continue

			names = (
				bold(other.part_name or other.part_number),
				bold(row.part_name or row.part_number),
				bold(row.item_code),
			)
			if other_materials != materials:
				problems.append(
					_(
						"Assemblies {0} and {1} are mapped to item {2} but have different raw materials."
					).format(*names)
				)
			elif self.get_assembly_settings(other.node_id) != self.get_assembly_settings(row.node_id):
				problems.append(
					_(
						"Assemblies {0} and {1} are mapped to item {2} but have different operations, secondary items or process loss."
					).format(*names)
				)

		return problems

	def get_assembly_settings(self, node_id: int) -> tuple:
		secondary_items = SecondaryItems(self.design)
		operations = [
			(
				row.operation,
				row.workstation_type,
				row.workstation,
				flt(row.time_in_mins),
				row.output_item,
				flt(row.output_quantity),
				flt(row.yield_percentage),
				cint(row.is_subcontracted),
				row.service_item,
				cint(row.is_parallel),
			)
			for row in self.get_stages(node_id).rows
		]
		rows = sorted(
			secondary_items.get_bom_rows(node_id, 1),
			key=lambda row: (row["item_code"] or "", row["secondary_item_type"] or ""),
		)
		return secondary_items.get_process_loss_percentage(node_id), rows, operations

	def get_cycle_problems(self, used: set[int]) -> list[str]:
		problems = []
		for row in self.design.items:
			if row.node_id not in used or not row.item_code:
				continue

			parent = self.parts.get(row.parent_node_id)
			ancestor_items = {self.design.item_code}
			while parent:
				ancestor_items.add(parent.item_code)
				parent = self.parts.get(parent.parent_node_id)

			if row.item_code in ancestor_items:
				problems.append(
					_("Part {0} is mapped to item {1}, which is also its own assembly.").format(
						bold(row.part_name or row.part_number), bold(row.item_code)
					)
				)

		return problems

	def get_bom_order(self) -> list[int]:
		order = []

		def visit(node_id: int):
			for row in self.children[node_id]:
				if self.children[row.node_id]:
					visit(row.node_id)

			order.append(node_id)

		visit(0)
		return order

	def make_bom(self, node_id: int, boms: dict[str, str]) -> str:
		stages = self.get_stages(node_id)
		quantity = self.get_bom_quantity(node_id)
		stage_boms = self.make_stage_boms(node_id, boms, quantity)
		bom = self.new_bom(node_id)
		bom.update(
			{
				"with_operations": 1 if stages.rows else 0,
				"track_semi_finished_goods": 1 if stages.is_tracked else 0,
				"skip_semi_finished_goods": 1 if stages.is_skipped else 0,
				"transfer_material_against": "Job Card" if stages.is_tracked else "Work Order",
			}
		)
		for index in range(len(stages.rows)):
			bom.append("operations", stages.get_bom_operation(index, quantity, stage_boms.get(index)))
			for previous_output in stages.get_previous_outputs(index, quantity):
				bom.append("items", previous_output)

		for part, qty in self.merge_rows(node_id):
			bom_item = self.get_bom_item(part.item_code, qty * quantity, part.uom, boms, part)
			bom_item.update(stages.get_material_fields(part.operation_id))
			bom.append("items", bom_item)

		self.add_secondary_items(bom, node_id, quantity)
		return self.submit_bom(bom)

	def make_stage_boms(self, node_id: int, boms: dict[str, str], quantity: float) -> dict[int, str]:
		"""A subcontracted operation gets a BOM of its own output, and a Subcontracting BOM for it."""
		stages = self.get_stages(node_id)
		stage_boms = {}
		for index, row in enumerate(stages.rows):
			if row.is_subcontracted:
				stage_boms[index] = self.make_stage_bom(node_id, index, boms, quantity)
				make_subcontracting_bom(stages.get_output_item(index), stage_boms[index], row.service_item)

		return stage_boms

	def make_stage_bom(self, node_id: int, index: int, boms: dict[str, str], quantity: float) -> str:
		stages = self.get_stages(node_id)
		bom = self.new_bom(node_id)
		bom.update(
			{
				"item": stages.get_output_item(index),
				"quantity": stages.get_output_quantity(index, quantity),
				"is_default": 0,
				"is_phantom_bom": 0,
				"bom_creator_item": "",
			}
		)
		for previous_output in stages.get_previous_outputs(index, quantity):
			previous_output.pop("operation_row_id")
			bom.append("items", previous_output)

		for part, qty in self.merge_rows(node_id):
			if stages.get_index(part.operation_id) == index:
				bom.append("items", self.get_bom_item(part.item_code, qty * quantity, part.uom, boms, part))

		return self.submit_bom(bom)

	def merge_rows(self, node_id: int) -> list[tuple]:
		stages = self.get_stages(node_id)
		merged = {}
		for row in self.children[node_id]:
			key = (row.item_code, row.uom, stages.get_index(row.operation_id))
			part, qty = merged.get(key, (row, 0))
			merged[key] = (part, qty + flt(row.qty))

		return list(merged.values())


def make_subcontracting_bom(item_code: str, bom_no: str, service_item: str):
	"""Each item has one active Subcontracting BOM, so a new revision replaces the old one."""
	active = frappe.db.get_value(
		"Subcontracting BOM",
		{"finished_good": item_code, "is_active": 1},
		[
			"name",
			"finished_good_bom",
			"service_item",
			"finished_good_qty",
			"service_item_qty",
			"service_item_uom",
		],
		as_dict=True,
	)
	if active and (active.finished_good_bom, active.service_item) == (bom_no, service_item):
		return

	quantities = {"finished_good_qty": 1, "service_item_qty": 1}
	if active:
		frappe.db.set_value("Subcontracting BOM", active.name, "is_active", 0)
		if active.service_item == service_item:
			quantities = {
				"finished_good_qty": active.finished_good_qty,
				"service_item_qty": active.service_item_qty,
				"service_item_uom": active.service_item_uom,
			}

	frappe.get_doc(
		{
			"doctype": "Subcontracting BOM",
			"finished_good": item_code,
			"finished_good_bom": bom_no,
			"service_item": service_item,
			"is_active": 1,
			**quantities,
		}
	).insert()
