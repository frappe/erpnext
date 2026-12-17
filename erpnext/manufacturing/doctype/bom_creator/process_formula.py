# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict
from functools import cached_property

import frappe
from frappe import _
from frappe.utils import cint, flt

from erpnext.manufacturing.doctype.workstation_type.workstation_type import (
	PACKING_MACHINE_MODELS,
	get_workstation_details,
)
from erpnext.stock.doctype.item.item import get_uom_conv_factor

WEIGHT_TOLERANCE = 0.001
QTY_PRECISION = 9


class ProcessFormula:
	def __init__(self, design):
		self.design = design
		self.stages = [row for row in design.operations if not cint(row.bom_node_id)]

	@cached_property
	def item(self):
		fields = ["item_name", "stock_uom", "weight_per_unit", "weight_uom"]
		return frappe.get_cached_value("Item", self.design.item_code, fields, as_dict=True) or frappe._dict()

	@property
	def packing_stage(self):
		last = self.stages[-1] if self.stages else None
		return last if last and self.is_packing_machine(last) else None

	@property
	def process_stages(self):
		return [stage for stage in self.stages if stage is not self.packing_stage]

	@property
	def materials(self):
		return [
			row for row in self.design.materials if not cint(row.bom_node_id) and not row.from_operation_id
		]

	@property
	def packing_id(self):
		return cint(self.packing_stage.operation_id) if self.packing_stage else None

	@property
	def raw_materials(self):
		return [row for row in self.materials if cint(row.operation_id) != self.packing_id]

	@property
	def packing_materials(self):
		return [row for row in self.materials if cint(row.operation_id) == self.packing_id]

	@property
	def packing_item_codes(self) -> set[str]:
		return {row.item_code for row in self.packing_materials if row.item_code}

	@property
	def balance_row(self):
		return next((row for row in self.raw_materials if row.is_balance_item), None)

	@property
	def output_weight(self):
		return flt(self.item.weight_per_unit)

	@cached_property
	def machines(self):
		return get_workstation_details(
			tuple(sorted({row.workstation for row in self.stages if row.workstation}))
		)

	def get_machine_warehouse(self, stage):
		return self.machines.get(stage.workstation, {}).get("warehouse")

	def is_packing_machine(self, stage):
		return self.machines.get(stage.workstation, {}).get("machine_model") in PACKING_MACHINE_MODELS

	@property
	def sequences(self):
		"""Operations in table order, grouped with the parallel operations below them."""
		sequences = []
		for stage in self.stages:
			if sequences and cint(stage.is_parallel):
				sequences[-1].append(stage)
			else:
				sequences.append([stage])
		return sequences

	@property
	def stage_outputs(self):
		if self.design.skip_semi_finished_goods:
			return {}

		return {
			cint(stage.operation_id): stage.output_item for stage in self.process_stages if stage.output_item
		}

	@cached_property
	def weight_factors(self):
		items = [row.item_code for row in self.raw_materials]
		items += list(self.stage_outputs.values())
		return get_weight_factors(items, self.item.weight_uom)

	def get_weight(self, item_code, qty):
		factor = flt(self.weight_factors.get(item_code))
		return flt(qty) / factor if factor else 0

	def get_stock_qty(self, item_code, weight):
		return flt(weight) * flt(self.weight_factors.get(item_code))

	@property
	def can_compute(self):
		return (
			self.output_weight > 0
			and bool(self.item.weight_uom)
			and bool(self.packing_stage and self.process_stages)
			and all(0 < flt(stage.yield_percentage) <= 100 for stage in self.process_stages)
			and all(flt(self.weight_factors.get(row.item_code)) for row in self.raw_materials)
		)

	def get_charged_weights(self, balance_weight=0.0):
		charged = defaultdict(float)
		for row in self.raw_materials:
			weight = balance_weight if row.is_balance_item else self.get_weight(row.item_code, row.qty)
			charged[cint(row.operation_id)] += weight
		return charged

	def get_flows(self, charged):
		flows, carried = {}, 0.0
		for sequence in self.sequences:
			sequence = [stage for stage in sequence if stage is not self.packing_stage]
			for stage in sequence:
				weight = carried / len(sequence) + charged[cint(stage.operation_id)]
				flows[cint(stage.operation_id)] = (weight, weight * flt(stage.yield_percentage) / 100)
			if sequence:
				carried = sum(flows[cint(stage.operation_id)][1] for stage in sequence)
		return flows, carried

	@property
	def balance_weight(self):
		empty = self.get_flows(self.get_charged_weights(0))[1]
		unit = self.get_flows(self.get_charged_weights(1))[1] - empty
		return (self.output_weight - empty) / unit if unit > 0 else 0

	@property
	def charged_balance_weight(self):
		return self.balance_weight if self.balance_row else 0

	@property
	def charged_weight(self):
		return sum(self.get_charged_weights(self.charged_balance_weight).values())

	@property
	def made_weight(self):
		return self.get_flows(self.get_charged_weights(self.charged_balance_weight))[1]

	def get_weight_losses(self) -> dict[int, float]:
		"""Weight each process operation loses through its yield, for one unit of the finished good."""
		if not self.can_compute:
			return {}

		flows = self.get_flows(self.get_charged_weights(self.charged_balance_weight))[0]
		return {operation_id: weight - output for operation_id, (weight, output) in flows.items()}

	def get_input_weights(self) -> dict[int, float]:
		"""Weight that goes into each process operation, for one unit of the finished good."""
		if not self.can_compute:
			return {}

		flows = self.get_flows(self.get_charged_weights(self.charged_balance_weight))[0]
		return {operation_id: weight for operation_id, (weight, _output) in flows.items()}

	def apply(self):
		self.set_sequence_ids()
		self.set_finished_good_output()
		self.set_material_uoms()
		if not self.can_compute:
			for stage in self.stages:
				stage.batch_output_quantity = 0
			return

		balance = self.charged_balance_weight
		if self.balance_row:
			qty = self.get_stock_qty(self.balance_row.item_code, balance)
			self.balance_row.qty = flt(max(qty, 0), QTY_PRECISION)

		flows = self.get_flows(self.get_charged_weights(balance))[0]
		for stage in self.process_stages:
			if output_item := self.stage_outputs.get(cint(stage.operation_id)):
				weight = flows[cint(stage.operation_id)][1]
				stage.output_quantity = flt(self.get_stock_qty(output_item, weight), QTY_PRECISION)
		self.packing_stage.output_quantity = 1
		self.set_batch_output_quantities()

	def set_batch_output_quantities(self):
		"""What each operation makes for the Finished Good Quantity, for the Operations table."""
		batch = flt(self.design.qty)
		outputs = self.stage_outputs
		for stage in self.stages:
			makes_item = stage is self.packing_stage or cint(stage.operation_id) in outputs
			stage.batch_output_quantity = flt(stage.output_quantity) * batch if makes_item else 0

	def set_finished_good_output(self):
		"""The last operation makes the finished good. With skipped semi-finished goods, no other operation makes an item."""
		for stage in self.stages:
			if stage.output_item == self.design.item_code or self.design.skip_semi_finished_goods:
				stage.output_item = None

		if self.stages:
			self.stages[-1].output_item = self.design.item_code

	def set_sequence_ids(self):
		if self.stages:
			self.stages[0].is_parallel = 0

		for sequence_id, stages in enumerate(self.sequences, start=1):
			for stage in stages:
				stage.sequence_id = sequence_id

	@cached_property
	def stock_uoms(self):
		return dict(
			frappe.get_all(
				"Item",
				filters={"name": ("in", [row.item_code for row in self.materials if row.item_code])},
				fields=["name", "stock_uom"],
				as_list=True,
			)
		)

	def set_material_uoms(self):
		for row in self.materials:
			if row.item_code and not row.uom:
				row.uom = self.stock_uoms.get(row.item_code)

	def get_stage_inputs(self):
		inputs = []
		for previous, sequence in zip(self.sequences, self.sequences[1:], strict=False):
			for stage in sequence:
				inputs.extend(
					frappe._dict(stage=stage, source=source, qty=flt(source.output_quantity) / len(sequence))
					for source in previous
				)
		return inputs

	def get_problems(self):
		return [
			*self.get_product_problems(),
			*self.get_formula_problems(),
			*self.get_stage_problems(),
			*self.get_material_row_problems(),
		]

	def get_material_row_problems(self):
		problems = []
		if any(not cint(row.bom_node_id) and row.from_operation_id for row in self.design.materials):
			problems.append(
				_(
					"Remove the stage outputs from the materials. Each stage passes its output on by Sequence ID."
				)
			)
		makers = {item_code: operation_id for operation_id, item_code in self.stage_outputs.items()}
		for row in self.materials:
			if row.item_code == self.design.item_code:
				problems.append(
					_("Remove {0} from the materials of {1}. It is the finished good of this design.").format(
						row.item_code, self.get_stage_name(row.operation_id)
					)
				)
			elif row.item_code in makers:
				problems.append(
					_(
						"Remove {0} from the materials of {1}. It is made by {2}, which passes it to the next operation."
					).format(
						row.item_code,
						self.get_stage_name(row.operation_id),
						self.get_stage_name(makers[row.item_code]),
					)
				)
		for row in self.materials:
			stock_uom = self.stock_uoms.get(row.item_code)
			if row.uom and stock_uom and row.uom != stock_uom:
				problems.append(_("Use the stock UOM {0} for {1}").format(stock_uom, row.item_code))
		return problems

	def get_product_problems(self):
		problems = []
		if self.design.item_code and (self.output_weight <= 0 or not self.item.weight_uom):
			problems.append(_("Set Weight Per Unit and Weight UOM on {0}").format(self.design.item_code))
		if not self.design.raw_material_warehouse:
			problems.append(_("Set the Raw Material Warehouse"))
		return problems

	def get_formula_problems(self):
		materials = self.raw_materials
		if not materials:
			return [_("Add at least one raw material")]

		problems = []
		items = [row.item_code for row in materials]
		if duplicates := {item for item in items if item and items.count(item) > 1}:
			problems.append(
				_("Raw material {0} is in the formula more than once").format(", ".join(duplicates))
			)
		if len([row for row in materials if row.is_balance_item]) > 1:
			problems.append(_("Only one raw material can be the balance item"))
		if any(not row.is_balance_item and flt(row.qty) <= 0 for row in materials):
			problems.append(_("Every raw material needs a quantity above zero"))
		if self.can_compute:
			problems.extend(self.get_balance_problems())
		packing_items = self.packing_item_codes
		return problems + self.get_unit_problems([item for item in items if item not in packing_items])

	def get_balance_problems(self):
		batch = flt(self.design.qty) or 1
		uom = self.item.weight_uom
		if self.balance_row and self.balance_weight <= 0:
			return [
				_("The other raw materials already make the batch, so {0} has nothing to top up").format(
					self.balance_row.item_code
				)
			]
		made = self.made_weight
		if not self.balance_row and abs(made - self.output_weight) > self.output_weight * WEIGHT_TOLERANCE:
			return [
				_(
					"The formula makes {0} {1} but the batch needs {2} {1}. Change a quantity or pick a balance item."
				).format(flt(made * batch, 3), uom, flt(self.output_weight * batch, 3))
			]
		return []

	def get_unit_problems(self, item_codes):
		if not self.item.weight_uom:
			return []
		return [
			_("Set the Weight Per Unit of {1}, or add {0} to its units of measure").format(
				self.item.weight_uom, item_code
			)
			for item_code in item_codes
			if item_code and not self.weight_factors.get(item_code)
		]

	def get_stage_problems(self):
		problems = []
		if not self.process_stages:
			problems.append(_("Add at least one process operation before packing"))
		if self.stages and not self.packing_stage:
			problems.append(_("End with exactly one packing operation, a Filling Line or a Bagging Line"))
		if any(self.is_packing_machine(stage) for stage in self.process_stages):
			problems.append(_("Only the last operation can pack the finished good"))
		if self.packing_stage and not self.packing_materials:
			problems.append(_("Add at least one packing material"))
		for row in self.raw_materials:
			if row.item_code in self.packing_item_codes:
				problems.append(
					_(
						"Remove {0} from the materials of {1}. It is already a packing material of {2}."
					).format(
						row.item_code,
						self.get_stage_name(row.operation_id),
						self.get_stage_name(self.packing_id),
					)
				)

		outputs = list(self.stage_outputs.values())
		for item_code in sorted({item for item in outputs if outputs.count(item) > 1}):
			problems.append(
				_(
					"{0} is made by more than one operation. Give each operation its own semi-finished good."
				).format(item_code)
			)

		for number, stage in enumerate(self.stages, start=1):
			problems.extend(self.get_problems_for_stage(number, stage))
		return problems + self.get_sequence_problems() + self.get_first_sequence_problems()

	def get_stage_name(self, operation_id) -> str:
		for number, stage in enumerate(self.stages, start=1):
			if cint(stage.operation_id) == cint(operation_id):
				return stage.operation or _("operation {0}").format(number)
		return _("operation {0}").format(operation_id)

	def get_problems_for_stage(self, number, stage):
		problems = []
		if not stage.operation:
			problems.append(_("Select an Operation for operation {0}").format(number))
		if not stage.workstation:
			problems.append(_("Operation {0} needs a Workstation").format(number))
		elif not self.get_machine_warehouse(stage):
			problems.append(_("Set a warehouse on workstation {0}").format(stage.workstation))
		if stage is self.packing_stage:
			return problems

		if not 0 < flt(stage.yield_percentage) <= 100:
			problems.append(_("Operation {0} needs a yield above 0% and up to 100%").format(number))
		return problems + self.get_unit_problems([self.stage_outputs.get(cint(stage.operation_id))])

	def get_sequence_problems(self):
		if len(self.stages) > 1 and len(self.sequences[-1]) > 1:
			return [
				_("Clear Parallel on the last operation. It runs on its own, after all other operations.")
			]
		return []

	def get_first_sequence_problems(self):
		charged = {cint(row.operation_id) for row in self.raw_materials}
		first = self.sequences[0] if self.process_stages else []
		return [
			_("Operation {0} starts the process, so give it at least one raw material").format(
				self.stages.index(stage) + 1
			)
			for stage in first
			if stage is not self.packing_stage and cint(stage.operation_id) not in charged
		]


def get_weight_factors(item_codes, weight_uom):
	item_codes = list(set(filter(None, item_codes)))
	if not item_codes or not weight_uom:
		return {}

	items = frappe.get_all(
		"Item",
		filters={"name": ("in", item_codes)},
		fields=["name", "stock_uom", "weight_per_unit", "weight_uom"],
	)
	item_factors = dict(
		frappe.get_all(
			"UOM Conversion Detail",
			filters={"parenttype": "Item", "parent": ("in", item_codes), "uom": weight_uom},
			fields=["parent", "conversion_factor"],
			as_list=1,
		)
	)

	factors = {}
	for item in items:
		if item.stock_uom == weight_uom:
			factors[item.name] = 1.0
		else:
			factors[item.name] = (
				item_factors.get(item.name)
				or get_uom_conv_factor(weight_uom, item.stock_uom)
				or get_factor_from_unit_weight(item, weight_uom)
			)
	return factors


def get_factor_from_unit_weight(item, weight_uom):
	if not item.weight_uom:
		return 0
	unit_weight = flt(item.weight_per_unit) * flt(get_uom_conv_factor(item.weight_uom, weight_uom))
	return 1 / unit_weight if unit_weight > 0 else 0
