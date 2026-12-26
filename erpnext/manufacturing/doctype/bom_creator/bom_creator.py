# Copyright (c) 2023, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _, bold
from frappe.core.doctype.file.utils import find_file_by_url
from frappe.model.document import Document
from frappe.utils import cint, flt, get_link_to_form, sbool
from frappe.utils.background_jobs import is_job_enqueued

from erpnext.manufacturing.doctype.bom_creator.bom_csv_file import read_bom_csv_file
from erpnext.manufacturing.doctype.bom_creator.item_matcher import ItemMatcher
from erpnext.manufacturing.doctype.bom_creator.material_cost import MaterialCost
from erpnext.manufacturing.doctype.bom_creator.operation_plan import OperationPlan
from erpnext.manufacturing.doctype.bom_creator.part_tree_plan import PartTreePlan
from erpnext.manufacturing.doctype.bom_creator.secondary_items import SecondaryItems
from erpnext.manufacturing.doctype.bom_creator.step_file import read_step_file

DESIGN_FILE_READERS = {"step": read_step_file, "stp": read_step_file, "csv": read_bom_csv_file}
PART_MODEL_FORMATS = ("step", "stp", "stl", "glb")
MAPPING_FIELDS = (
	"item_code",
	"item_name",
	"uom",
	"exclude_from_bom",
	"do_not_explode",
	"bom_no",
	"is_phantom_item",
	"sourced_by_supplier",
	"operation_id",
	"instruction",
	"process_loss_percentage",
)


class BOMCreator(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.manufacturing.doctype.bom_creator_item.bom_creator_item import BOMCreatorItem
		from erpnext.manufacturing.doctype.bom_creator_material.bom_creator_material import BOMCreatorMaterial
		from erpnext.manufacturing.doctype.bom_creator_operation.bom_creator_operation import (
			BOMCreatorOperation,
		)
		from erpnext.manufacturing.doctype.bom_creator_secondary_item.bom_creator_secondary_item import (
			BOMCreatorSecondaryItem,
		)

		amended_from: DF.Link | None
		buying_price_list: DF.Link | None
		company: DF.Link
		conversion_rate: DF.Float
		currency: DF.Link
		default_warehouse: DF.Link | None
		design_file: DF.Attach | None
		design_name: DF.Data | None
		error_log: DF.Text | None
		formula_tolerance: DF.Percent
		is_phantom: DF.Check
		item_code: DF.Link
		item_group: DF.Link | None
		item_name: DF.Data | None
		items: DF.Table[BOMCreatorItem]
		manufacturing_type: DF.Literal["Discrete", "Process"]
		materials: DF.Table[BOMCreatorMaterial]
		naming_series: DF.Literal["BOM-CRE-.YYYY.-"]
		operations: DF.Table[BOMCreatorOperation]
		part_number: DF.Data | None
		plc_conversion_rate: DF.Float
		previous_revision: DF.Link | None
		price_list_currency: DF.Link | None
		process_loss_percentage: DF.Percent
		project: DF.Link | None
		qty: DF.Float
		raw_material_cost: DF.Currency
		raw_material_warehouse: DF.Link | None
		remarks: DF.TextEditor | None
		revision: DF.Int
		rm_cost_as_per: DF.Literal["Valuation Rate", "Last Purchase Rate", "Price List"]
		secondary_items: DF.Table[BOMCreatorSecondaryItem]
		set_rate_based_on_warehouse: DF.Check
		skip_semi_finished_goods: DF.Check
		status: DF.Literal[
			"Draft", "Submitted", "In Progress", "Completed", "Failed", "Superseded", "Cancelled"
		]
		uom: DF.Link | None
		with_operations: DF.Check
	# end: auto-generated types

	def validate(self):
		self.reset_parts_with_changed_item()
		if self.has_value_changed("design_file") and self.design_file:
			self.import_design_file()

		self.set_design_name()
		self.item_group = self.item_group or frappe.db.get_single_value("Stock Settings", "item_group")
		self.set_part_structure()
		self.validate_part_models()
		self.validate_existing_boms()
		self.validate_finished_good()
		self.set_operation_settings()
		self.set_assemblies()
		self.validate_operations_enabled_in_manufacturing_settings()
		OperationPlan(self).validate()
		self.validate_part_operations()
		SecondaryItems(self).validate()
		self.set_revision_changes()
		MaterialCost(self).set_costs()
		self.set_status()

	def on_update(self):
		self.show_bom_problems()

	def show_bom_problems(self):
		problems = self.get_bom_plan().get_problems()
		if problems:
			frappe.msgprint(
				"<br>".join([bold(_("Fix these before creating BOMs")), *problems]),
				indicator="orange",
				alert=True,
			)

	def before_submit(self):
		OperationPlan(self).validate_semi_finished_goods_are_used()

	def on_submit(self):
		self.update_previous_revision_status()

	def before_update_after_submit(self):
		self.validate_design_can_change()
		self.validate_cad_parts_unchanged()
		self.validate_finished_good()
		self.set_part_structure()
		self.reset_parts_with_changed_item()
		self.validate_part_models()
		self.validate_existing_boms()
		self.set_operation_settings()
		self.set_assemblies()
		self.validate_operations_enabled_in_manufacturing_settings()
		OperationPlan(self).validate()
		self.validate_part_operations()
		SecondaryItems(self).validate()
		self.set_revision_changes()
		MaterialCost(self).set_costs()

	def on_update_after_submit(self):
		self.set_status(save=True)
		self.show_bom_problems()

	def before_cancel(self):
		self.set_status()

	def on_cancel(self):
		self.update_previous_revision_status()

	def get_status(self) -> str:
		if self.docstatus == 0:
			return "Draft"

		if self.docstatus == 2:
			return "Cancelled"

		if frappe.db.exists("BOM Creator", {"previous_revision": self.name, "docstatus": 1}):
			return "Superseded"

		if self.get_bom_plan().has_all_boms():
			return "Completed"

		return self.status if self.status in ("In Progress", "Failed") else "Submitted"

	def set_status(self, save: bool = False):
		self.status = self.get_status()
		if save:
			self.db_set("status", self.status, notify=True)

	def update_previous_revision_status(self):
		if self.previous_revision:
			frappe.get_doc("BOM Creator", self.previous_revision).set_status(save=True)

	def set_design_name(self):
		if not self.design_name and self.item_code:
			self.design_name = frappe.get_cached_value("Item", self.item_code, "item_name") or self.item_code

		if not self.design_name:
			frappe.throw(_("Set the Design Name or the Finished Good."), title=_("Missing Design Name"))

	@property
	def is_process_manufacturing(self) -> bool:
		return self.manufacturing_type == "Process"

	def validate_finished_good(self):
		if self.is_phantom and (self.is_process_manufacturing or self.with_operations):
			frappe.throw(_("A phantom BOM cannot have operations or use process manufacturing."))

		if not self.item_code:
			return

		is_stock_item = frappe.get_cached_value("Item", self.item_code, "is_stock_item")
		if is_stock_item and self.is_phantom:
			frappe.throw(_("Phantom BOM cannot be created for stock item {0}.").format(self.item_code))
		elif not is_stock_item and not self.is_phantom:
			frappe.throw(
				_("Non-phantom BOM cannot be created for non-stock item {0}.").format(self.item_code)
			)

	def set_operation_settings(self):
		"""Process manufacturing always has operations. A discrete design keeps only what its BOMs use."""
		if self.is_process_manufacturing:
			self.with_operations = 1
			return

		self.set("materials", [])
		if self.with_operations:
			return

		self.skip_semi_finished_goods = 0
		self.set("operations", [])
		for row in self.items:
			row.operation_id = 0

	def validate_part_operations(self):
		operation_ids = {(cint(row.bom_node_id), cint(row.operation_id)) for row in self.operations}
		for row in self.items:
			if row.operation_id and (cint(row.parent_node_id), cint(row.operation_id)) not in operation_ids:
				frappe.throw(
					_("Row #{0}: the operation of part {1} is not an operation of its assembly.").format(
						row.idx, bold(row.part_name or row.part_number)
					),
					title=_("Invalid Operation"),
				)

	def set_assemblies(self):
		"""Name the assembly of each operation and secondary item. In a discrete design the last operation of an assembly makes it, and with skipped semi-finished goods no other operation makes an item."""
		names = {0: self.design_name} | {
			cint(row.node_id): row.part_name or row.part_number for row in self.items
		}
		for row in [*self.operations, *self.secondary_items]:
			row.assembly = names.get(cint(row.bom_node_id))

		if not self.is_process_manufacturing:
			self.set_assembly_outputs()
			self.set_assembly_sequences()

	def set_assembly_outputs(self):
		item_codes = {0: self.item_code} | {cint(row.node_id): row.item_code for row in self.items}
		for row in self.operations:
			if self.skip_semi_finished_goods or row.output_item == item_codes.get(cint(row.bom_node_id)):
				row.output_item = None

		last_operations = {cint(row.bom_node_id): row for row in self.operations}
		for node_id, row in last_operations.items():
			row.output_item = item_codes.get(node_id)

	def set_assembly_sequences(self):
		"""Number the operations of each assembly in table order. A parallel operation shares the number of the one above it."""
		sequence_ids = {}
		for row in self.operations:
			node_id = cint(row.bom_node_id)
			if node_id not in sequence_ids:
				row.is_parallel = 0

			if not cint(row.is_parallel):
				sequence_ids[node_id] = sequence_ids.get(node_id, 0) + 1

			row.sequence_id = sequence_ids[node_id]

	def validate_operations_enabled_in_manufacturing_settings(self):
		label = self.get_operations_field_label()
		if not label or frappe.get_single_value("Manufacturing Settings", "enable_operations_and_job_cards"):
			return

		doc_before_save = self.get_doc_before_save()
		if doc_before_save and doc_before_save.get_operations_field_label():
			return

		frappe.throw(
			_("Cannot use {0} as {1} is disabled in {2}").format(
				bold(label),
				bold(_("Enable Operations & Job Cards")),
				get_link_to_form("Manufacturing Settings", "Manufacturing Settings"),
			),
			title=_("Operations Not Enabled"),
		)

	def get_operations_field_label(self) -> str | None:
		if self.is_phantom or not self.with_operations:
			return None

		if self.is_process_manufacturing:
			return _("Process Manufacturing")

		return self.meta.get_translated_label("with_operations")

	def import_design_file(self):
		design = read_design_file(self.design_file)
		self.design_name = self.design_name or design["design_name"]
		self.part_number = self.part_number or design["part_number"]

		old_paths = get_part_paths(self.items)
		old_rows = {old_paths[row.node_id]: row for row in self.items}
		manual_rows = [row for row in self.items if row.source == "Manual"]

		self.set("items", [])
		self.append_cad_parts(design["parts"], 0, (), old_rows)
		self.append_manual_parts(manual_rows, old_paths)

		new_node_ids = {path: node_id for node_id, path in get_part_paths(self.items).items()}
		OperationPlan(self).remap_nodes(
			{node_id: new_node_ids[path] for node_id, path in old_paths.items() if path in new_node_ids}
		)

	def append_cad_parts(self, nodes: list[dict], parent_node_id: int, parent_path: tuple, old_rows: dict):
		occurrences = defaultdict(int)
		for node in nodes:
			occurrences[node["part_number"]] += 1
			path = (*parent_path, get_path_name(node["part_number"], occurrences[node["part_number"]]))
			row = self.append(
				"items",
				{
					"node_id": len(self.items) + 1,
					"parent_node_id": parent_node_id,
					"part_number": node["part_number"],
					"part_name": node["part_name"],
					"description": node["description"],
					"qty": get_quantity(old_rows.get(path), node["quantity"]),
					"design_quantity": node["quantity"],
					"source": "CAD File",
					"do_not_explode": 1,
					**get_mapping(old_rows.get(path)),
				},
			)
			self.append_cad_parts(node["children"], row.node_id, path, old_rows)

	def append_manual_parts(self, manual_rows: list, old_paths: dict):
		new_node_ids = {path: node_id for node_id, path in get_part_paths(self.items).items()}
		new_node_ids[()] = 0
		for row in manual_rows:
			parent_path = old_paths.get(row.parent_node_id, ())
			if parent_path not in new_node_ids:
				frappe.msgprint(
					_("Part {0} was removed because its assembly is not in the new design file.").format(
						bold(row.part_number)
					)
				)
				continue

			new_row = self.append(
				"items", {**row.as_dict(no_default_fields=True), "node_id": len(self.items) + 1}
			)
			new_row.parent_node_id = new_node_ids[parent_path]
			new_node_ids[old_paths[row.node_id]] = new_row.node_id

	def set_part_structure(self):
		last_node_id = max((row.node_id or 0 for row in self.items), default=0)
		for row in self.items:
			self.set_part_number(row)
			if not row.node_id:
				last_node_id += 1
				row.node_id = last_node_id

		node_ids = {row.node_id for row in self.items}
		for row in self.items:
			if row.parent_node_id and row.parent_node_id not in node_ids:
				frappe.throw(
					_("Row #{0}: Parent Node {1} does not exist.").format(row.idx, row.parent_node_id),
					title=_("Invalid Parent Node"),
				)

		parent_node_ids = {row.parent_node_id for row in self.items}
		for row in self.items:
			row.is_expandable = 1 if row.node_id in parent_node_ids else 0

		get_part_paths(self.items)

	def set_part_number(self, row):
		row.part_number = row.part_number or row.item_code
		if not row.part_number:
			frappe.throw(_("Row #{0}: set the Part Number or the Item.").format(row.idx))

		if not row.part_name and row.item_code:
			row.part_name = row.item_name or frappe.get_cached_value("Item", row.item_code, "item_name")

	def validate_part_models(self):
		for row in self.items:
			if row.model_file and row.model_file.rsplit(".", 1)[-1].lower() not in PART_MODEL_FORMATS:
				frappe.throw(
					_("Row #{0}: attach the 3D model as a STEP, STL or GLB file.").format(row.idx),
					title=_("Invalid 3D Model"),
				)

			if row.placements and not isinstance(frappe.parse_json(row.placements), list):
				frappe.throw(_("Row #{0}: the placements in the model are not valid.").format(row.idx))

	def reset_parts_with_changed_item(self):
		"""Parts whose item changed since the last save drop the conversion factor and BOM carried over from the old item."""
		for row in self.items:
			saved = row.get_doc_before_save()
			if not saved or saved.item_code == row.item_code:
				continue

			if row.uom == saved.uom and flt(row.conversion_factor) == flt(saved.conversion_factor):
				row.conversion_factor = 0
			if row.bom_no == saved.bom_no:
				row.bom_no = None

	def validate_existing_boms(self):
		rows = [
			row for row in self.items if row.bom_no and not row.do_not_explode and not row.exclude_from_bom
		]
		if not rows:
			return

		boms = {
			bom.name: bom
			for bom in frappe.get_all(
				"BOM",
				filters={"name": ("in", list({row.bom_no for row in rows}))},
				fields=["name", "item", "docstatus", "is_active"],
			)
		}
		for row in rows:
			bom = boms.get(row.bom_no)
			if not bom or bom.item != row.item_code or bom.docstatus != 1 or not bom.is_active:
				frappe.throw(
					_("Row #{0}: BOM {1} is not an active, submitted BOM of item {2}.").format(
						row.idx, bold(row.bom_no), bold(row.item_code)
					),
					title=_("Invalid BOM"),
				)

	def validate_design_can_change(self):
		before_save = self.get_doc_before_save()
		if self.is_process_manufacturing or before_save.is_process_manufacturing:
			frappe.throw(
				_("A submitted process design cannot be changed. Make a new revision to change it."),
				title=_("Not Allowed"),
			)

		status = before_save.get_status()
		if status not in ("Submitted", "Failed"):
			frappe.throw(
				_("A design with the status {0} cannot be changed. Make a new revision to change it.").format(
					bold(_(status))
				),
				title=_("Not Allowed"),
			)

	def validate_cad_parts_unchanged(self):
		before = self.get_doc_before_save()
		if not before:
			return

		cad_node_ids = {row.node_id for row in self.items if row.source == "CAD File"}
		removed = [
			row.part_number
			for row in before.items
			if row.source == "CAD File" and row.node_id not in cad_node_ids
		]
		if removed:
			frappe.throw(
				_("Parts from the submitted design file cannot be removed: {0}").format(", ".join(removed)),
				title=_("Not Allowed"),
			)

	def set_revision_changes(self):
		if not self.previous_revision:
			return

		previous_quantities = get_part_quantities(self.get_previous_parts())
		paths = get_part_paths(self.items)
		for row in self.items:
			previous_quantity = previous_quantities.get(paths[row.node_id])
			if previous_quantity is None:
				row.change_type = "Added"
			elif flt(previous_quantity) != get_design_quantity(row):
				row.change_type = "Quantity Changed"
			else:
				row.change_type = ""

	def get_previous_parts(self) -> list:
		return frappe.get_all(
			"BOM Creator Item",
			filters={"parent": self.previous_revision, "parenttype": "BOM Creator"},
			fields=["node_id", "parent_node_id", "part_number", "part_name", "qty", "design_quantity"],
			order_by="idx",
		)

	@frappe.whitelist()
	def get_revision_changes(self) -> dict:
		if not self.previous_revision:
			frappe.throw(_("This design has no previous revision."))

		frappe.has_permission("BOM Creator", "read", doc=self.previous_revision, throw=True)
		previous_parts = self.get_previous_parts()
		previous_paths = get_part_paths(previous_parts)
		previous_rows = {previous_paths[row.node_id]: row for row in previous_parts}
		current_paths = get_part_paths(self.items)
		changes = {"added": [], "removed": [], "quantity_changed": []}

		for row in self.items:
			path = current_paths[row.node_id]
			previous = previous_rows.pop(path, None)
			if not previous:
				changes["added"].append(get_change(row, path, None))
			elif get_design_quantity(previous) != get_design_quantity(row):
				changes["quantity_changed"].append(get_change(row, path, previous))

		changes["removed"] = [get_change(None, path, row) for path, row in previous_rows.items()]
		return changes

	@frappe.whitelist(methods=["POST"])
	def make_new_revision(self) -> str:
		self.check_permission("write")
		if self.docstatus != 1:
			frappe.throw(_("Submit this design before making a new revision."))

		if frappe.db.exists("BOM Creator", {"previous_revision": self.name, "docstatus": ("<", 2)}):
			frappe.throw(_("A newer revision of this design already exists."))

		revision = frappe.copy_doc(self, ignore_no_copy=False)
		revision.docstatus = 0
		revision.revision = self.revision + 1
		revision.previous_revision = self.name
		revision.insert()
		return revision.name

	def get_bom_plan(self) -> OperationPlan | PartTreePlan:
		return OperationPlan(self) if self.is_process_manufacturing else PartTreePlan(self)

	def get_used_parts(self) -> list:
		node_ids = self.get_bom_plan().get_used_node_ids()
		return [row for row in self.items if row.node_id in node_ids]

	@frappe.whitelist()
	def get_suggested_items(self) -> dict:
		parts = [row for row in self.items if not row.item_code and not row.exclude_from_bom]
		return ItemMatcher(parts).get_matches()

	@frappe.whitelist(methods=["POST"])
	def create_items(self, item_group: str, stock_uom: str) -> list[str]:
		self.check_permission("write")
		frappe.has_permission("Item", "create", throw=True)

		created = []
		rows = [row for row in self.get_used_parts() if not row.item_code]
		items = get_items_by_code([row.part_number for row in rows])
		for row in rows:
			if row.part_number not in items:
				item_code = make_item(row.part_number, row.part_name, row.description, item_group, stock_uom)
				items[row.part_number] = frappe._dict(name=item_code, stock_uom=stock_uom)
				created.append(item_code)

			row.item_code = items[row.part_number].name
			row.uom = items[row.part_number].stock_uom

		self.save()
		return created

	@property
	def create_boms_job_id(self) -> str:
		return f"bom_creator_create_boms::{self.name}"

	@frappe.whitelist(methods=["POST"])
	def enqueue_create_boms(self):
		self.check_permission("submit")
		frappe.has_permission("BOM", "submit", throw=True)
		if any(row.is_subcontracted for row in self.operations):
			frappe.has_permission("Subcontracting BOM", "create", throw=True)
		self.validate_can_create_boms()
		self.get_bom_plan().validate_can_make_boms()
		self.db_set({"status": "In Progress", "error_log": None}, notify=True)
		frappe.enqueue_doc(
			"BOM Creator",
			self.name,
			"create_boms",
			queue="short",
			timeout=600,
			enqueue_after_commit=True,
			job_id=self.create_boms_job_id,
			deduplicate=True,
		)

		frappe.msgprint(_("The BOMs are being created. The status changes when they are ready."), alert=True)

	def validate_can_create_boms(self):
		if self.docstatus != 1:
			frappe.throw(_("Submit this design before creating BOMs."))

		if self.status == "Superseded":
			frappe.throw(_("This design has a newer revision. Create BOMs from the latest revision."))

		if self.status == "Completed":
			frappe.throw(_("BOMs are already created from this design. Cancel them to create them again."))

		if is_job_enqueued(self.create_boms_job_id):
			frappe.throw(_("The BOMs of this design are being created. Wait until the status changes."))

	def create_boms(self):
		self.db_set({"status": "In Progress", "error_log": None})
		try:
			self.get_bom_plan().make_boms()
		except Exception:
			frappe.db.rollback()
			self.db_set(
				{"status": "Failed", "error_log": frappe.get_traceback(with_context=True)}, notify=True
			)
			return

		self.status = "Submitted"
		self.set_status(save=True)


@frappe.whitelist()
def get_bom_tree(bom_no: str, include_sub_assemblies: bool = False) -> list[dict]:
	frappe.has_permission("BOM", "read", doc=bom_no, throw=True)
	# stored name of the root, and the usual error if it does not exist; sub-BOM links are stored names
	bom_no = frappe.get_doc("BOM", bom_no).name
	include_sub_assemblies = sbool(include_sub_assemblies)
	boms = get_bom_items_tree(bom_no, include_sub_assemblies)
	return get_bom_rows(bom_no, include_sub_assemblies, {bom_no}, boms)


def get_bom_items_tree(bom_no: str, include_sub_assemblies: bool) -> dict[str, frappe._dict]:
	"""Return quantity and items of the BOM and its sub-assembly BOMs, one level per query."""
	boms = {}
	level = {bom_no}
	while level:
		quantities = frappe.get_all(
			"BOM", filters={"name": ["in", list(level)]}, fields=["name", "quantity"], as_list=True
		)
		boms.update({name: frappe._dict(quantity=quantity, bom_items=[]) for name, quantity in quantities})
		items = frappe.get_all(
			"BOM Item",
			filters={"parent": ["in", list(level)], "parenttype": "BOM", "parentfield": "items"},
			fields=[
				"parent",
				"item_code",
				"item_name",
				"description",
				"qty",
				"uom",
				"conversion_factor",
				"do_not_explode",
				"bom_no",
				"is_phantom_item",
				"sourced_by_supplier",
			],
			order_by="idx",
		)
		for item in items:
			boms[item.parent].bom_items.append(item)

		level = (
			{item.bom_no for item in items if item.bom_no} - boms.keys() if include_sub_assemblies else set()
		)

	return boms


def get_bom_rows(bom_no: str, include_sub_assemblies: bool, visited: set, boms: dict) -> list[dict]:
	bom = boms[bom_no]
	rows = []
	for item in bom.bom_items:
		expand = include_sub_assemblies and item.bom_no and item.bom_no not in visited
		if expand:
			frappe.has_permission("BOM", "read", doc=item.bom_no, throw=True)

		rows.append(
			{
				"item_code": item.item_code,
				"item_name": item.item_name,
				"description": item.description,
				"qty": flt(item.qty) / (flt(bom.quantity) or 1),
				"uom": item.uom,
				"conversion_factor": item.conversion_factor,
				"do_not_explode": 1 if expand or not item.bom_no else item.do_not_explode,
				"bom_no": "" if expand else item.bom_no,
				"is_phantom_item": item.is_phantom_item,
				"sourced_by_supplier": item.sourced_by_supplier,
				"children": get_bom_rows(item.bom_no, True, visited | {item.bom_no}, boms) if expand else [],
			}
		)

	return rows


def read_design_file(file_url: str) -> dict:
	file = find_file_by_url(file_url)
	if not file:
		frappe.throw(_("You cannot read the design file {0}.").format(file_url), frappe.PermissionError)

	extension = file.file_name.rsplit(".", 1)[-1].lower()
	if extension not in DESIGN_FILE_READERS:
		frappe.throw(_("Attach a STEP file (.step or .stp) or a CSV file."), title=_("Invalid Design File"))

	content = file.get_content()
	if isinstance(content, bytes):
		content = content.decode("utf-8", errors="replace")

	return DESIGN_FILE_READERS[extension](content)


def get_part_paths(parts: list) -> dict[int, tuple]:
	rows = {row.node_id: row for row in parts}
	names = get_path_names(parts)
	paths = {}
	for row in parts:
		path, current = [], row
		while current:
			if len(path) > len(rows):
				frappe.throw(_("Part {0} is inside its own assembly.").format(bold(row.part_number)))

			path.append(names[current.node_id])
			current = rows.get(current.parent_node_id)

		paths[row.node_id] = tuple(reversed(path))

	return paths


def get_path_names(parts: list) -> dict[int, str]:
	occurrences = defaultdict(int)
	names = {}
	for row in parts:
		sibling = (cint(row.parent_node_id), row.part_number)
		occurrences[sibling] += 1
		names[row.node_id] = get_path_name(row.part_number, occurrences[sibling])

	return names


def get_path_name(part_number: str, occurrence: int) -> str:
	return part_number if occurrence == 1 else f"{part_number} ({occurrence})"


def get_part_quantities(parts: list) -> dict[tuple, float]:
	paths = get_part_paths(parts)
	return {paths[row.node_id]: get_design_quantity(row) for row in parts}


def get_change(row, path: tuple, previous) -> dict:
	current = row or previous
	return {
		"part_number": current.part_number,
		"part_name": current.part_name,
		"path": " > ".join(path),
		"previous_quantity": get_design_quantity(previous) if previous else None,
		"quantity": get_design_quantity(row) if row else None,
	}


def get_design_quantity(row) -> float:
	return flt(row.get("design_quantity")) or flt(row.qty)


def get_quantity(old_row, design_quantity: float) -> float:
	if old_row and flt(old_row.qty) != get_design_quantity(old_row):
		return old_row.qty

	return design_quantity


def get_mapping(row) -> dict:
	if not row:
		return {}

	return {field: row.get(field) for field in MAPPING_FIELDS}


def get_items_by_code(item_codes: list[str]) -> dict:
	if not item_codes:
		return {}

	items = frappe.get_all("Item", filters={"name": ("in", item_codes)}, fields=["name", "stock_uom"])
	return {item.name: item for item in items}


def make_item(
	item_code: str, item_name: str, description: str | None, item_group: str, stock_uom: str
) -> str:
	item = frappe.new_doc("Item")
	item.update(
		{
			"item_code": item_code,
			"item_name": item_name or item_code,
			"description": description or item_name or item_code,
			"item_group": item_group,
			"stock_uom": stock_uom,
			"is_stock_item": 1,
			"include_item_in_manufacturing": 1,
		}
	)
	item.insert()
	return item.name
