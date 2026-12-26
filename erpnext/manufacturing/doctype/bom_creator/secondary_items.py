# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.utils import cint, flt

COMPONENT_COST = "% of Component Cost"


class SecondaryItems:
	"""Secondary items and process loss of the BOMs a design makes."""

	def __init__(self, design):
		self.design = design

	def validate(self):
		self.validate_process_loss()
		plan = self.design.get_bom_plan()
		levels = {0} if self.design.is_process_manufacturing else self.get_assembly_node_ids()
		self.set_uoms()
		seen = set()
		allocated = defaultdict(float)
		for row in self.design.secondary_items:
			self.validate_row(row, plan, levels, seen)
			if row.valuation_type != COMPONENT_COST:
				row.cost_allocation_per = 0
			if row.valuation_type != "Manual":
				row.cost = 0
			allocated[cint(row.bom_node_id)] += flt(row.cost_allocation_per)

		for node_id, total in allocated.items():
			if flt(total, 6) > 100:
				frappe.throw(
					_(
						"The secondary items of {0} take {1}% of the cost. It cannot be more than 100%."
					).format(bold(self.get_level_name(plan, node_id)), flt(total, 2)),
					title=_("Invalid Cost Allocation"),
				)

	def get_assembly_node_ids(self) -> set[int]:
		return {0} | {cint(row.parent_node_id) for row in self.design.items}

	def validate_process_loss(self):
		rows = [(self.design.design_name or self.design.item_code, self.design.process_loss_percentage)]
		rows += [(row.part_name or row.part_number, row.process_loss_percentage) for row in self.design.items]
		for name, percentage in rows:
			if flt(percentage) >= 100:
				frappe.throw(
					_("The Process Loss % of {0} must be less than 100.").format(bold(name)),
					title=_("Invalid Process Loss"),
				)

	def validate_row(self, row, plan, levels: set[int], seen: set):
		node_id = cint(row.bom_node_id)
		label = _("Secondary Items row #{0}").format(row.idx)
		if node_id not in levels:
			frappe.throw(
				_("{0}: {1} is not made by a BOM of this design.").format(label, bold(row.item_code)),
				title=_("Invalid Secondary Item"),
			)

		if flt(row.qty) <= 0:
			frappe.throw(_("{0}: set the quantity of {1}.").format(label, bold(row.item_code)))

		if flt(row.process_loss_per) >= 100:
			frappe.throw(_("{0}: the Process Loss % must be less than 100.").format(label))

		key = (node_id, row.item_code, row.secondary_item_type)
		if key in seen:
			frappe.throw(
				_("{0}: {1} is already a {2} of this BOM.").format(
					label, bold(row.item_code), _(row.secondary_item_type)
				)
			)
		seen.add(key)

		if row.valuation_type != "Valuation Rate" and row.item_code == plan.get_node_item(node_id):
			frappe.throw(_("{0}: the item made by the BOM cannot be its own secondary item.").format(label))

	def set_uoms(self):
		rows = [row for row in self.design.secondary_items if row.item_code and not row.uom]
		if not rows:
			return

		stock_uoms = dict(
			frappe.get_all(
				"Item",
				filters={"name": ("in", list({row.item_code for row in rows}))},
				fields=["name", "stock_uom"],
				as_list=True,
			)
		)
		for row in rows:
			row.uom = stock_uoms.get(row.item_code)

	@staticmethod
	def get_level_name(plan, node_id: int) -> str:
		if not node_id:
			return plan.design.design_name or plan.design.item_code

		part = plan.parts[node_id]
		return part.part_name or part.part_number

	def get_problems(self, plan) -> list[str]:
		"""Process loss quantities in a whole-number unit, which the BOM refuses."""
		precision = frappe.get_precision("BOM", "process_loss_qty")
		losses = []
		for node_id in plan.get_bom_node_ids():
			quantity = plan.get_bom_quantity(node_id)
			if percentage := self.get_process_loss_percentage(node_id):
				losses.append((plan.get_node_item(node_id), quantity * percentage / 100))
			for row in self.design.secondary_items:
				if cint(row.bom_node_id) == node_id and flt(row.process_loss_per):
					qty = flt(row.qty) * self.get_quantity_factor(quantity)
					losses.append((row.item_code, qty * flt(row.process_loss_per) / 100))

		whole_number_items = get_whole_number_items({item_code for item_code, _qty in losses})
		return [
			_("The process loss of {0} is {1}, but its unit of measure takes only whole numbers.").format(
				bold(item_code), flt(qty, precision)
			)
			for item_code, qty in losses
			if item_code in whole_number_items and flt(qty, precision) % 1
		]

	def get_quantity_factor(self, quantity: float) -> float:
		"""A process design enters secondary items for the batch, a discrete design for one unit."""
		return 1 if self.design.is_process_manufacturing else quantity

	def get_bom_rows(self, node_id: int, quantity: float) -> list[dict]:
		factor = self.get_quantity_factor(quantity)
		return [
			{
				"secondary_item_type": row.secondary_item_type,
				"item_code": row.item_code,
				"qty": flt(row.qty) * factor,
				"uom": row.uom,
				"valuation_type": row.valuation_type,
				"cost_allocation_per": row.cost_allocation_per,
				"cost": flt(row.cost) * factor,
				"process_loss_per": row.process_loss_per,
			}
			for row in self.design.secondary_items
			if cint(row.bom_node_id) == node_id
		]

	def get_process_loss_percentage(self, node_id: int) -> float:
		if self.design.is_process_manufacturing:
			return 0

		part = next((row for row in self.design.items if row.node_id == node_id), None)
		return flt(part.process_loss_percentage if part else self.design.process_loss_percentage)


def get_whole_number_items(item_codes: set) -> set[str]:
	if not item_codes:
		return set()

	item = frappe.qb.DocType("Item")
	uom = frappe.qb.DocType("UOM")
	rows = (
		frappe.qb.from_(item)
		.join(uom)
		.on(uom.name == item.stock_uom)
		.select(item.name)
		.where(item.name.isin(list(item_codes)) & (uom.must_be_whole_number == 1))
		.run(pluck=True)
	)
	return set(rows)
