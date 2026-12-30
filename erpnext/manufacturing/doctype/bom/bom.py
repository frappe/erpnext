# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import re
from collections import deque

import frappe
from frappe import _, bold
from frappe.model.document import Document
from frappe.query_builder import Field
from frappe.query_builder.functions import Count, IfNull, Max, Min, NullIf, Sum
from frappe.utils import cast, cint, cstr, flt, get_link_to_form, parse_json, today
from frappe.utils.caching import request_cache
from frappe.website.website_generator import WebsiteGenerator

import erpnext
from erpnext.accounts.default_accounts import OPERATING_COST, STOCK_ADJUSTMENT, get_default_account
from erpnext.setup.utils import get_exchange_rate
from erpnext.stock.doctype.item.item import _get_item_details
from erpnext.stock.get_item_details import get_conversion_factor, get_price_list_rate

form_grid_templates = {"items": "templates/form_grid/item_grid.html"}


# Backward-compatible re-exports: these were moved to mapper.py / services/.
# Re-importing here preserves whitelist dotted-paths and external imports.
from erpnext.manufacturing.doctype.bom.mapper import (
	get_bom_diff,
	get_children,
	item_query,
	make_variant_bom,
)
from erpnext.manufacturing.doctype.bom.services.costing import (
	BOMCostingService,
	get_exploded_good_qty,
	get_secondary_process_loss_qty,
)
from erpnext.manufacturing.doctype.bom.services.exploded_items import (
	BOMExplodedItemsService,
)
from erpnext.manufacturing.doctype.bom.services.operations_cost import (
	add_additional_cost,
	add_non_stock_items_cost,
	add_operating_cost_component_wise,
	add_operations_cost,
	get_component_account,
	get_op_cost_from_sub_assemblies,
	get_secondary_items_from_sub_assemblies,
)


class BOMRecursionError(frappe.ValidationError):
	pass


class BOMTree:
	"""Full tree representation of a BOM"""

	# specifying the attributes to save resources
	# ref: https://docs.python.org/3/reference/datamodel.html#slots
	__slots__ = ["name", "child_items", "is_bom", "item_code", "qty", "exploded_qty", "bom_qty", "good_qty"]

	def __init__(
		self, name: str, is_bom: bool = True, exploded_qty: float = 1.0, qty: float = 1, is_root: bool = True
	) -> None:
		self.name = name  # name of node, BOM number if is_bom else item_code
		self.child_items: list["BOMTree"] = []  # list of child items
		self.is_bom = is_bom  # true if the node is a BOM and not a leaf item
		self.item_code: str = None  # item_code associated with node
		self.qty = qty  # required unit quantity to make one unit of parent item.
		self.exploded_qty = exploded_qty  # total exploded qty required for making root of tree.
		if not self.is_bom:
			self.item_code = self.name
		else:
			self.__create_tree(is_root)

	def __create_tree(self, is_root):
		bom = frappe.get_cached_doc("BOM", self.name)
		self.item_code = bom.item
		self.bom_qty = bom.quantity
		# a sub-assembly is made in excess of its process loss, as in the exploded items
		self.good_qty = bom.quantity if is_root else get_exploded_good_qty(bom)

		for item in bom.get("items", []):
			qty = item.stock_qty / self.good_qty  # quantity per unit
			exploded_qty = self.exploded_qty * qty
			if item.bom_no:
				child = BOMTree(item.bom_no, exploded_qty=exploded_qty, qty=qty, is_root=False)
				self.child_items.append(child)
			else:
				self.child_items.append(
					BOMTree(item.item_code, is_bom=False, exploded_qty=exploded_qty, qty=qty)
				)

	def level_order_traversal(self) -> list["BOMTree"]:
		"""Get level order traversal of tree.
		E.g. for following tree the traversal will return list of nodes in order from top to bottom.
		BOM:
		        - SubAssy1
		                - item1
		                - item2
		        - SubAssy2
		                - item3
		        - item4

		returns = [SubAssy1, item1, item2, SubAssy2, item3, item4]
		"""
		traversal = []
		q = deque()
		q.append(self)

		while q:
			node = q.popleft()

			for child in node.child_items:
				traversal.append(child)
				q.append(child)

		return traversal

	def __str__(self) -> str:
		return (
			f"{self.item_code}{' - ' + self.name if self.is_bom else ''} qty(per unit): {self.qty}"
			f" exploded_qty: {self.exploded_qty}"
		)

	def __repr__(self, level: int = 0) -> str:
		rep = "┃  " * (level - 1) + "┣━ " * (level > 0) + str(self) + "\n"
		for child in self.child_items:
			rep += child.__repr__(level=level + 1)
		return rep


class BOM(WebsiteGenerator):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.manufacturing.doctype.bom_explosion_item.bom_explosion_item import BOMExplosionItem
		from erpnext.manufacturing.doctype.bom_item.bom_item import BOMItem
		from erpnext.manufacturing.doctype.bom_operation.bom_operation import BOMOperation
		from erpnext.manufacturing.doctype.bom_secondary_item.bom_secondary_item import BOMSecondaryItem

		allow_alternative_item: DF.Check
		amended_from: DF.Link | None
		backflush_based_on: DF.Literal["", "BOM", "Material Transferred for Manufacture"]
		base_operating_cost: DF.Currency
		base_raw_material_cost: DF.Currency
		base_secondary_items_cost: DF.Currency
		base_total_cost: DF.Currency
		bom_creator: DF.Link | None
		bom_creator_item: DF.Data | None
		buying_price_list: DF.Link | None
		company: DF.Link
		conversion_rate: DF.Float
		cost_allocation: DF.Currency
		cost_allocation_per: DF.Percent
		currency: DF.Link
		default_source_warehouse: DF.Link | None
		default_target_warehouse: DF.Link | None
		description: DF.TextEditor | None
		exploded_items: DF.Table[BOMExplosionItem]
		fg_based_operating_cost: DF.Check
		formula_tolerance: DF.Percent
		has_variants: DF.Check
		image: DF.AttachImage | None
		inspection_required: DF.Check
		is_active: DF.Check
		is_default: DF.Check
		is_phantom_bom: DF.Check
		item: DF.Link
		item_name: DF.Data | None
		items: DF.Table[BOMItem]
		operating_cost: DF.Currency
		operating_cost_per_bom_quantity: DF.Currency
		operations: DF.Table[BOMOperation]
		plc_conversion_rate: DF.Float
		price_list_currency: DF.Link | None
		process_loss_percentage: DF.Percent
		process_loss_qty: DF.Float
		project: DF.Link | None
		quality_inspection_template: DF.Link | None
		quantity: DF.Float
		raw_material_cost: DF.Currency
		rm_cost_as_per: DF.Literal["Valuation Rate", "Last Purchase Rate", "Price List"]
		route: DF.SmallText | None
		routing: DF.Link | None
		secondary_items: DF.Table[BOMSecondaryItem]
		secondary_items_cost: DF.Currency
		set_qty_based_on_percentage: DF.Check
		show_in_website: DF.Check
		show_items: DF.Check
		show_operations: DF.Check
		skip_semi_finished_goods: DF.Check
		thumbnail: DF.Data | None
		total_cost: DF.Currency
		track_semi_finished_goods: DF.Check
		transfer_material_against: DF.Literal["", "Work Order", "Job Card"]
		uom: DF.Link | None
		web_long_description: DF.TextEditor | None
		website_image: DF.AttachImage | None
		with_operations: DF.Check
	# end: auto-generated types

	website = frappe._dict(
		# page_title_field = "item_name",
		condition_field="show_in_website",
		template="templates/generators/bom.html",
	)

	def autoname(self):
		# ignore amended documents while calculating current index
		search_key = f"{self.doctype}-{self.item}%"
		existing_boms = frappe.get_all(
			"BOM", filters={"name": search_key, "amended_from": ["is", "not set"]}, pluck="name"
		)

		index = self.get_index_for_bom(existing_boms)
		name = self._build_bom_name(index)

		if frappe.db.exists("BOM", name):
			existing_boms = frappe.get_all(
				"BOM", filters={"name": ("like", search_key), "amended_from": ["is", "not set"]}, pluck="name"
			)

			index = self.get_index_for_bom(existing_boms)
			name = f"{self.doctype}-{self.item}-{'%.3i' % index}"

		self.name = name

	def _build_bom_name(self, index):
		prefix = self.doctype
		suffix = "%.3i" % index  # convert index to string (1 -> "001")
		bom_name = f"{prefix}-{self.item}-{suffix}"

		if len(bom_name) <= 140:
			return bom_name

		# since max characters for name is 140, remove enough characters from the
		# item name to fit the prefix, suffix and the separators
		truncated_length = 140 - (len(prefix) + len(suffix) + 2)
		truncated_item_name = self.item[:truncated_length]
		# if a partial word is found after truncate, remove the extra characters
		truncated_item_name = truncated_item_name.rsplit(" ", 1)[0]
		return f"{prefix}-{truncated_item_name}-{suffix}"

	def get_index_for_bom(self, existing_boms):
		index = 1
		if existing_boms:
			index = self.get_next_version_index(existing_boms)

		return index

	def onload(self):
		super().onload()

		self.set_onload_for_multi_level_bom()
		# the form previews these per batch, as is_costed_per_batch does
		operations = list({row.operation for row in self.operations if row.operation})
		self.set_onload(
			"batch_based_operations",
			operations
			and frappe.get_all(
				"Operation",
				filters={"name": ("in", operations), "create_job_card_based_on_batch_size": 1},
				pluck="name",
			),
		)

	def set_onload_for_multi_level_bom(self):
		use_multi_level_bom = frappe.db.get_value(
			"Property Setter",
			{"field_name": "use_multi_level_bom", "doc_type": "Work Order", "property": "default"},
			"value",
		)

		if use_multi_level_bom is None:
			use_multi_level_bom = 1

		self.set_onload("use_multi_level_bom", cint(use_multi_level_bom))

	@staticmethod
	def get_next_version_index(existing_boms: list[str]) -> int:
		# split by "/" and "-"
		delimiters = ["/", "-"]
		pattern = "|".join(map(re.escape, delimiters))
		bom_parts = [re.split(pattern, bom_name) for bom_name in existing_boms]

		# filter out BOMs that do not follow the following formats: BOM/ITEM/001, BOM-ITEM-001
		valid_bom_parts = list(filter(lambda x: len(x) > 1 and x[-1], bom_parts))

		# extract the current index from the BOM parts
		if valid_bom_parts:
			# handle cancelled and submitted documents
			indexes = [cint(part[-1]) for part in valid_bom_parts]
			index = max(indexes) + 1
		else:
			index = 1

		return index

	def before_validate(self):
		for item in self.items:
			if not item.conversion_factor and item.uom:
				item.conversion_factor = get_conversion_factor(item.item_code, item.uom)["conversion_factor"]

	def validate(self):
		self.route = frappe.scrub(self.name).replace("_", "-")

		if not self.company:
			frappe.throw(_("Please select a Company first."), title=_("Mandatory"))

		self._validate_setup()
		self._validate_materials_and_cost()
		self._validate_uoms_and_goods()

	def _validate_setup(self):
		self.validate_operations_enabled_in_manufacturing_settings()
		self.clear_operations()
		self.clear_inspection()
		self.validate_main_item()
		self.validate_currency()
		self.set_operation_finished_goods()
		self.set_materials_based_on_operation_bom()
		self.set_conversion_rate()
		self.set_plc_conversion_rate()
		self.validate_uom_is_interger()

	def _validate_materials_and_cost(self):
		self.set_qty_from_percentage()
		self.set_bom_material_details()
		self.set_secondary_items_details()
		self.validate_materials()
		self.validate_transfer_against()
		self.set_routing_operations()
		self.validate_operations()
		self.update_stock_qty()
		self.calculate_cost()
		self.update_exploded_items(save=False)
		self.update_cost(update_parent=False, from_child_bom=True, update_hour_rate=False, save=False)

	def _validate_uoms_and_goods(self):
		self.set_process_loss_qty()
		self.validate_uoms()
		self.set_default_uom()
		self.validate_semi_finished_goods()
		self.validate_batch_split_operations()
		self.validate_secondary_items()
		self.validate_secondary_items_valuation_types()
		self.validate_secondary_items_cost()
		self.validate_total_cost_allocation()

	def set_operation_finished_goods(self):
		"""Fill each operation's FG item where it is unambiguous: the final operation produces
		this BOM's item, an operation with a BOM produces that BOM's item. Runs before
		set_materials_based_on_operation_bom so derived rows get their materials expanded."""
		if not self.track_semi_finished_goods:
			return

		for row in self.operations:
			if row.bom_no and not row.finished_good:
				row.finished_good = frappe.get_cached_value("BOM", row.bom_no, "item")

		self.set_default_last_step()

		for row in self.operations:
			if row.is_final_finished_good and not row.finished_good:
				row.finished_good = self.item

		self.clear_skipped_semi_finished_goods()

	def clear_skipped_semi_finished_goods(self):
		if not self.skip_semi_finished_goods:
			return

		for row in self.operations:
			if not row.is_final_finished_good:
				row.update({"finished_good": None, "bom_no": None, "finished_good_qty": 0})

	def set_default_last_step(self):
		if not self.operations or any(row.is_final_finished_good for row in self.operations):
			return

		makes_bom_item = [row for row in self.operations if row.finished_good == self.item]
		if self.skip_semi_finished_goods:
			self.operations[-1].is_final_finished_good = 1
		elif len(makes_bom_item) == 1:
			makes_bom_item[0].is_final_finished_good = 1
		elif not makes_bom_item and not self.operations[-1].finished_good:
			self.operations[-1].is_final_finished_good = 1

	def validate_semi_finished_goods(self):
		if not self.track_semi_finished_goods or not self.operations:
			return

		problems = self.get_output_item_problems() + self.get_last_step_problems()
		problems.extend(self.get_skipped_step_problems())
		if self.docstatus == 1:
			problems.extend(self.get_raw_material_problems())

		if problems:
			frappe.throw(problems, title=_("Fix These Steps"), as_list=True)

	def get_step_label(self, row):
		return _("Step {0} ({1})").format(row.idx, bold(row.operation))

	def get_output_item_problems(self):
		problems = []
		for row in self.operations:
			if not row.finished_good and (row.is_final_finished_good or not self.skip_semi_finished_goods):
				problems.append(
					_("{0}: choose the Output Item, that is the item this step makes.").format(
						self.get_step_label(row)
					)
				)
			elif row.is_final_finished_good and row.finished_good != self.item:
				problems.append(
					_("{0}: this is the Last Step, so its Output Item must be {1}.").format(
						self.get_step_label(row), bold(self.item)
					)
				)

		return problems

	def get_last_step_problems(self):
		last_steps = [row for row in self.operations if row.is_final_finished_good]
		if not last_steps:
			return [
				_("Tick Last Step on the step that makes {0}. Its Output Item must be {0}.").format(
					bold(self.item)
				)
			]

		if len(last_steps) > 1:
			return [
				_("Only one step can be the Last Step, but it is ticked on steps {0}.").format(
					", ".join(str(row.idx) for row in last_steps)
				)
			]

		if self.skip_semi_finished_goods and not self.operations[-1].is_final_finished_good:
			return [
				_(
					"{0} is the Last Step, so move it to the end. With Skip Semi-Finished Goods, the steps after it have no item to carry their cost to."
				).format(self.get_step_label(last_steps[0]))
			]

		return []

	def get_skipped_step_problems(self):
		if not self.skip_semi_finished_goods:
			return []

		problems = []
		for row in self.operations:
			if row.is_final_finished_good:
				continue

			if row.is_subcontracted:
				problems.append(
					_("{0}: a subcontracted step must make an item, so untick Is Subcontracted.").format(
						self.get_step_label(row)
					)
				)
			if row.get("batch_split"):
				problems.append(
					_("{0}: Batch Split needs an item to split, so untick Batch Split.").format(
						self.get_step_label(row)
					)
				)

		return problems

	def get_raw_material_problems(self):
		if self.skip_semi_finished_goods:
			return []

		steps_with_materials = {cint(row.operation_row_id) for row in self.items if row.operation_row_id}

		return [
			_(
				"{0} has no raw materials. Click Add Raw Materials for this step in the Steps section, or select a BOM for its output item {1}."
			).format(self.get_step_label(row), bold(row.finished_good))
			for row in self.operations
			if row.finished_good and not row.bom_no and row.idx not in steps_with_materials
		]

	def validate_batch_split_operations(self):
		for row in self.operations:
			if not row.get("batch_split"):
				continue

			if not self.track_semi_finished_goods:
				frappe.throw(
					_(
						"Row #{0}: Batch Split is only supported when 'Produce Item per Operation' is enabled."
					).format(row.idx)
				)

			if flt(row.weight_per_piece) <= 0:
				frappe.throw(
					_("Row #{0}: Weight Per Piece is required for the Batch Split operation {1}.").format(
						row.idx, bold(row.operation)
					)
				)

			if row.finished_good:
				item_details = frappe.get_cached_value(
					"Item", row.finished_good, ["has_batch_no", "create_new_batch"], as_dict=1
				)
				if not item_details.has_batch_no or not item_details.create_new_batch:
					frappe.throw(
						_(
							"Row #{0}: The item {1} must have 'Has Batch No' and 'Automatically Create New Batch' enabled as the operation {2} is marked as Batch Split."
						).format(row.idx, bold(row.finished_good), bold(row.operation))
					)

	def validate_secondary_items(self):
		seen_items = set()
		for item in self.secondary_items:
			# every consumer merges secondary rows by item and type, so duplicates cannot
			# keep their own quantities, percentages or valuation mode
			key = (item.item_code, item.secondary_item_type or "")
			if key in seen_items:
				frappe.throw(
					_(
						"Row #{0}: Item {1} is already added with the same Type in the Secondary Items table."
					).format(item.idx, get_link_to_form("Item", item.item_code))
				)
			seen_items.add(key)

			if item.valuation_type != "Valuation Rate" and item.item_code == self.item:
				frappe.throw(
					_(
						"Row #{0}: Finished Good Item {1} cannot be added in the Secondary Items table."
					).format(item.idx, get_link_to_form("Item", item.item_code))
				)

			if item.process_loss_per >= 100:
				frappe.throw(
					_("Row #{0}: Process Loss Percentage should be less than 100% for {1} Item {2}").format(
						item.idx, item.secondary_item_type, get_link_to_form("Item", item.item_code)
					)
				)

	def validate_secondary_items_valuation_types(self):
		"""Percentage rows split what the own-cost rows leave, which can be less than nothing on repost."""
		valuation_types = {item.valuation_type for item in self.secondary_items}
		if "% of Component Cost" in valuation_types and valuation_types & {"Valuation Rate", "Manual"}:
			frappe.throw(
				_(
					"Secondary items cannot mix {0} with {1} or {2}. Use {0} for all secondary items, or use only {1} and {2}."
				).format(bold(_("% of Component Cost")), bold(_("Valuation Rate")), bold(_("Manual"))),
				title=_("Mixed Valuation Types"),
			)

	def set_default_uom(self):
		if not self.get("items"):
			return

		item_wise_uom = frappe._dict(
			frappe.get_all(
				"Item",
				filters={"name": ("in", [item.item_code for item in self.items])},
				fields=["name", "stock_uom"],
				as_list=1,
			)
		)

		for row in self.get("items"):
			if row.stock_uom != item_wise_uom.get(row.item_code):
				row.stock_uom = item_wise_uom.get(row.item_code)

	def get_context(self, context):
		context.parents = [{"name": "boms", "title": _("All BOMs")}]

	def on_update(self):
		frappe.cache().hdel("bom_children", self.name)
		self.check_recursion()

	def on_submit(self):
		self.manage_default_bom()
		self.update_bom_creator_status()
		self.warn_missing_operating_cost_account()

	def warn_missing_operating_cost_account(self):
		"""Manufacture entries need this account for the operating cost row."""
		if not flt(self.operating_cost) or not cint(erpnext.is_perpetual_inventory_enabled(self.company)):
			return

		if get_default_account(self.company, OPERATING_COST):
			return

		frappe.msgprint(
			_(
				"This BOM has an operating cost, but Company {0} has no Default Operating Cost Account. Set it before finishing Work Orders, or their Manufacture entries may need an Expense Account on the operating cost rows."
			).format(bold(self.company)),
			title=_("Missing Default Operating Cost Account"),
			indicator="orange",
		)

	def on_cancel(self):
		self.db_set("is_active", 0)
		self.db_set("is_default", 0)

		# check if used in any other bom
		self.validate_bom_links()
		self.manage_default_bom()
		self.update_bom_creator_status()

	def update_bom_creator_status(self):
		if not self.bom_creator:
			return

		if self.bom_creator_item:
			frappe.db.set_value(
				"BOM Creator Item",
				self.bom_creator_item,
				"bom_created",
				1 if self.docstatus == 1 else 0,
				update_modified=False,
			)

		doc = frappe.get_doc("BOM Creator", self.bom_creator)
		doc.set_status(save=True)

	def set_fg_cost_allocation(self):
		self.cost_allocation_per = flt(self.cost_allocation_per)
		total_secondary_items_per = 0
		own_cost = 0
		for item in self.secondary_items:
			if item.valuation_type in ("Valuation Rate", "Manual"):
				item.cost_allocation_per = 0
				own_cost += flt(item.cost)
			total_secondary_items_per += flt(item.cost_allocation_per)

		self.cost_allocation_per = flt(100 - total_secondary_items_per, self.precision("cost_allocation_per"))

		self.cost_allocation = flt(
			(self.raw_material_cost - own_cost) * self.cost_allocation_per / 100,
			self.precision("cost_allocation"),
		)

	def validate_secondary_items_cost(self):
		if flt(self.secondary_items_cost) > flt(self.raw_material_cost):
			frappe.throw(
				_("The cost of the secondary items cannot exceed the raw material cost of {0}.").format(
					frappe.bold(flt(self.raw_material_cost))
				)
			)

	def validate_total_cost_allocation(self):
		total_cost_allocation_per = flt(self.cost_allocation_per)
		for item in self.secondary_items:
			total_cost_allocation_per += flt(item.cost_allocation_per)

		if flt(total_cost_allocation_per, self.precision("cost_allocation_per")) != 100:
			frappe.throw(_("Cost allocation between finished goods and secondary items should equal 100%"))

	def on_update_after_submit(self):
		self.validate_bom_links()
		self.manage_default_bom()

	def get_item_det(self, item_code):
		item = _get_item_details(item_code)

		if not item:
			frappe.throw(_("Item: {0} does not exist in the system").format(item_code))

		return item

	@frappe.whitelist()
	def get_routing(self):
		if self.routing:
			frappe.has_permission("Routing", "read", self.routing, throw=True)

		self.set_operations_from_routing()

	def set_operations_from_routing(self):
		if not self.routing:
			return

		self.set("operations", [])
		for row in frappe.get_all(
			"BOM Operation",
			fields=self._get_routing_fields(),
			filters={"parenttype": "Routing", "parent": self.routing},
			order_by="sequence_id, idx",
		):
			child = self.append("operations", row)
			child.hour_rate = flt(row.hour_rate / self.conversion_rate, child.precision("hour_rate"))

	@staticmethod
	def _get_routing_fields():
		return [
			"sequence_id",
			"operation",
			"workstation",
			"workstation_type",
			"description",
			"time_in_mins",
			"batch_size",
			"operating_cost",
			"idx",
			"hour_rate",
			"set_cost_based_on_bom_qty",
			"fixed_time",
		]

	def set_bom_material_details(self):
		for item in self.get("items"):
			self.validate_bom_currency(item)

			if item.do_not_explode:
				item.bom_no = ""

			ret = self.get_bom_material_detail(
				{
					"company": self.company,
					"item_code": item.item_code,
					"item_name": item.item_name,
					"bom_no": item.bom_no,
					"stock_qty": item.stock_qty,
					"include_item_in_manufacturing": item.include_item_in_manufacturing,
					"qty": item.qty,
					"uom": item.uom,
					"stock_uom": item.stock_uom,
					"conversion_factor": item.conversion_factor,
					"sourced_by_supplier": item.sourced_by_supplier,
					"do_not_explode": item.do_not_explode,
					"set_rate_of_sub_assembly_item_based_on_bom": item.set_rate_of_sub_assembly_item_based_on_bom,
					"source_warehouse": item.source_warehouse or self.default_source_warehouse,
					"fetch_rate": True,
				}
			)

			for r in ret:
				if not item.get(r):
					item.set(r, ret[r])

	def set_secondary_items_details(self):
		for item in self.get("secondary_items"):
			args = {
				"item_code": item.item_code,
				"company": self.company,
				"uom": item.uom,
				"fetch_rate": False,
			}
			ret = self.get_bom_material_detail(args)
			for key, value in ret.items():
				if item.get(key) is None:
					item.set(key, value)

	@frappe.whitelist()
	def get_bom_material_detail(self, args: dict | str | None = None):
		"""Get raw material details like uom, desc and rate"""
		args = self._normalize_material_args(args)
		item = self.get_item_det(args["item_code"])

		args["bom_no"] = args.get("bom_no") or item and cstr(item["default_bom"]) or ""
		args["transfer_for_manufacture"] = (
			cstr(args.get("include_item_in_manufacturing", ""))
			or item
			and item.include_item_in_manufacturing
			or 0
		)
		args.update(item)

		# the form may send a stale price list exchange rate
		self.set_plc_conversion_rate()
		rate = self.get_rm_rate(args) if args.get("fetch_rate") else 0
		return self._build_rm_detail(args, item, rate)

	@staticmethod
	def _normalize_material_args(kwargs):
		if not kwargs:
			kwargs = frappe.form_dict.get("args")

		if isinstance(kwargs, str):
			import json

			kwargs = frappe.parse_json(kwargs)

		return kwargs

	def _build_rm_detail(self, args, item, rate):
		ret_item = {
			"item_name": item and args["item_name"] or "",
			"description": item and args["description"] or "",
			"image": item and args["image"] or "",
			"stock_uom": item and args["stock_uom"] or "",
			"uom": args["uom"] if args.get("uom") else item and args["stock_uom"] or "",
			"conversion_factor": args["conversion_factor"] if args.get("conversion_factor") else 1,
			"bom_no": args["bom_no"],
			"is_phantom_item": frappe.get_value("BOM", args["bom_no"], "is_phantom_bom")
			if args["bom_no"]
			else 0,
			"rate": rate,
			"qty": args.get("qty") or args.get("stock_qty") or 1,
			"stock_qty": args.get("stock_qty") or args.get("qty") or 1,
			"base_rate": flt(rate) * (flt(self.conversion_rate) or 1),
			"include_item_in_manufacturing": cint(args.get("transfer_for_manufacture")),
			"sourced_by_supplier": args.get("sourced_by_supplier", 0),
		}

		if ret_item["is_phantom_item"]:
			ret_item["do_not_explode"] = 0

		if args.get("do_not_explode"):
			ret_item["bom_no"] = ""

		return ret_item

	def manage_default_bom(self):
		"""Uncheck others if current one is selected as default or
		check the current one as default if it the only bom for the selected item,
		update default bom in item master
		"""
		if self.is_default and self.is_active:
			self._set_as_default_bom()
		elif (
			not frappe.db.exists(dict(doctype="BOM", docstatus=1, item=self.item, is_default=1))
			and self.is_active
		):
			self.db_set("is_default", 1)
			frappe.db.set_value("Item", self.item, "default_bom", self.name)
		else:
			self._unset_default_bom()

	def _set_as_default_bom(self):
		from frappe.model.utils import set_default

		set_default(self, "item")
		item = frappe.get_doc("Item", self.item)
		if item.default_bom != self.name:
			frappe.db.set_value("Item", self.item, "default_bom", self.name)

	def _unset_default_bom(self):
		self.db_set("is_default", 0)
		if frappe.db.get_value("Item", self.item, "default_bom") != self.name:
			return

		next_default = frappe.db.get_value(
			"BOM",
			{"item": self.item, "docstatus": 1, "is_active": 1, "name": ("!=", self.name)},
			"name",
			order_by="creation desc",
		)
		if next_default:
			frappe.db.set_value("BOM", next_default, "is_default", 1)

		frappe.db.set_value("Item", self.item, "default_bom", next_default)

	def validate_operations_enabled_in_manufacturing_settings(self):
		if not self.with_operations or frappe.get_single_value(
			"Manufacturing Settings", "enable_operations_and_job_cards"
		):
			return

		doc_before_save = self.get_doc_before_save()
		if doc_before_save and doc_before_save.with_operations:
			return

		frappe.throw(
			_("Cannot enable {0} as {1} is disabled in {2}").format(
				bold(self.meta.get_translated_label("with_operations")),
				bold(_("Enable Operations & Job Cards")),
				get_link_to_form("Manufacturing Settings", "Manufacturing Settings"),
			),
			title=_("Operations Not Enabled"),
		)

	def clear_operations(self):
		if not self.with_operations:
			self.set("operations", [])

		if not self.with_operations and self.track_semi_finished_goods:
			self.track_semi_finished_goods = 0

		if not self.track_semi_finished_goods:
			self.skip_semi_finished_goods = 0

	def clear_inspection(self):
		if not self.inspection_required:
			self.quality_inspection_template = None

	def validate_main_item(self):
		"""Validate main FG item"""
		item = self.get_item_det(self.item)
		if not item:
			frappe.throw(_("Item {0} does not exist in the system or has expired").format(self.item))
		else:
			ret = frappe.db.get_value("Item", self.item, ["description", "stock_uom", "item_name"])
			self.description = ret[0]
			self.uom = ret[1]
			self.item_name = ret[2]

		if not self.quantity:
			frappe.throw(_("Quantity should be greater than 0"))

	def set_qty_from_percentage(self):
		if not self.set_qty_based_on_percentage or not self.get("items"):
			return

		if self.track_semi_finished_goods:
			frappe.throw(
				_(
					"'Set Component Quantities Based On Percentage' cannot be used together with 'Produce Item per Operation', as the component rows are derived from the operation BOMs."
				),
				title=_("Invalid Formulation"),
			)

		percentage_rows = self.get("items")
		for row in percentage_rows:
			if not flt(row.percentage) and not row.is_balance_item:
				frappe.throw(
					_(
						"Row #{0}: A Percentage is required for the Item {1} as 'Set Component Quantities Based On Percentage' is enabled."
					).format(row.idx, bold(row.item_code)),
					title=_("Invalid Formulation"),
				)

		self._set_balance_item_percentage(percentage_rows)
		self._validate_total_percentage(percentage_rows)

		for row in percentage_rows:
			if not row.uom:
				row.uom = frappe.get_cached_value("Item", row.item_code, "stock_uom")

			row.qty = flt(
				flt(row.percentage) / 100 * flt(self.quantity) * self._uom_factor_from_batch_uom(row),
				row.precision("qty"),
			)

	def _validate_total_percentage(self, percentage_rows):
		total = sum(flt(row.percentage) for row in percentage_rows)
		if abs(total - 100) > 0.0001:
			frappe.throw(
				_(
					"The percentages of the components must total 100%. The current total is {0}%. To fill the remaining percentage automatically, mark one component as Balance Item."
				).format(flt(total)),
				title=_("Invalid Formulation"),
			)

	def _set_balance_item_percentage(self, percentage_rows):
		balance_rows = [row for row in percentage_rows if row.is_balance_item]
		if not balance_rows:
			return

		if len(balance_rows) > 1:
			frappe.throw(_("Only one component can be marked as Balance Item."))

		remaining = 100 - sum(flt(row.percentage) for row in percentage_rows if not row.is_balance_item)
		if remaining <= 0:
			frappe.throw(
				_(
					"The other components already total {0}%, so no percentage remains for the Balance Item {1}."
				).format(flt(100 - remaining), bold(balance_rows[0].item_code)),
				title=_("Invalid Formulation"),
			)

		balance_rows[0].percentage = remaining

	def _uom_factor_from_batch_uom(self, row):
		from erpnext.stock.doctype.item.item import get_uom_conv_factor

		factor = get_uom_conv_factor(self.uom, row.uom)
		if not factor:
			frappe.throw(
				_(
					"Row #{0}: The quantity of the Item {1} cannot be derived from its percentage because there is no UOM Conversion Factor from {2} to {3}."
				).format(row.idx, bold(row.item_code), bold(self.uom), bold(row.uom))
			)

		return flt(factor)

	def validate_currency(self):
		if self.rm_cost_as_per == "Price List":
			price_list_currency = frappe.db.get_value("Price List", self.buying_price_list, "currency")
			if price_list_currency not in (self.currency, self.company_currency()):
				frappe.throw(
					_("Currency of the price list {0} must be {1} or {2}").format(
						self.buying_price_list, self.currency, self.company_currency()
					)
				)

	def update_stock_qty(self):
		for m in self.get("items") + self.get("secondary_items"):
			if not m.conversion_factor or self.has_stale_conversion_factor(m):
				m.conversion_factor = flt(get_conversion_factor(m.item_code, m.uom)["conversion_factor"])
			if m.uom and m.qty:
				m.stock_qty = flt(m.conversion_factor) * flt(m.qty)
			if not m.uom and m.stock_uom:
				m.uom = m.stock_uom
				m.qty = m.stock_qty

	def has_stale_conversion_factor(self, row):
		"""Item or UOM changed but the conversion factor did not, e.g. through the API."""
		before = self.get_doc_before_save()
		previous = before and before.get(row.parentfield, {"name": row.name})
		precision = row.precision("conversion_factor")
		return bool(previous) and (
			(previous[0].item_code, previous[0].uom) != (row.item_code, row.uom)
			and flt(previous[0].conversion_factor, precision) == flt(row.conversion_factor, precision)
		)

	def validate_uom_is_interger(self):
		from erpnext.utilities.transaction_base import validate_uom_is_integer

		validate_uom_is_integer(self, "uom", "qty", "BOM Item")
		validate_uom_is_integer(self, "stock_uom", "stock_qty", "BOM Item")

	def set_conversion_rate(self):
		if self.currency == self.company_currency():
			self.conversion_rate = 1
		elif self.conversion_rate == 1 or flt(self.conversion_rate) <= 0 or self.has_stale_conversion_rate:
			self.conversion_rate = get_exchange_rate(
				self.currency, self.company_currency(), args="for_buying"
			)

	@property
	def has_stale_conversion_rate(self):
		"""Currency changed without a new conversion rate."""
		previous = self.get_doc_before_save()
		if not previous:
			return False

		precision = self.precision("conversion_rate")
		rate_unchanged = flt(previous.conversion_rate, precision) == flt(self.conversion_rate, precision)
		return previous.currency != self.currency and rate_unchanged

	def set_plc_conversion_rate(self):
		if self.rm_cost_as_per in ["Valuation Rate", "Last Purchase Rate"]:
			self.plc_conversion_rate = 1
			return

		if self.buying_price_list:
			self.price_list_currency = frappe.get_cached_value(
				"Price List", self.buying_price_list, "currency"
			)

		if not self.price_list_currency:
			return

		if self.price_list_currency == self.company_currency():
			self.plc_conversion_rate = 1
		elif self.price_list_currency == self.currency:
			self.plc_conversion_rate = self.conversion_rate
		else:
			self.plc_conversion_rate = (
				get_exchange_rate(self.price_list_currency, self.company_currency(), args="for_buying")
				or self.plc_conversion_rate
			)

	def validate_materials(self):
		"""Validate raw material entries"""

		if not self.get("items"):
			frappe.throw(_("Raw Materials cannot be blank."))

		check_list = []
		items = []
		for m in self.get("items"):
			if m.bom_no:
				validate_production_bom(m.item_code, m.bom_no)
			if flt(m.qty) <= 0:
				frappe.throw(_("Quantity required for Item {0} in row {1}").format(m.item_code, m.idx))
			check_list.append(m)
			items.append(m.item_code)

		if fixed_asset_items := frappe.db.get_all(
			"Item", filters={"item_code": ("in", items), "is_fixed_asset": 1}, pluck="name"
		):
			frappe.throw(
				_("Fixed Asset item {0} cannot be used in BOMs.").format(
					", ".join(get_link_to_form("Item", item) for item in fixed_asset_items)
				)
			)

		bom_items = {self.item, *items}
		bom_items.update(d.item_code for d in self.get("secondary_items"))
		bom_items.update(d.finished_good for d in self.get("operations") if d.finished_good)

		if disabled_items := frappe.db.get_all(
			"Item", filters={"item_code": ("in", list(bom_items)), "disabled": 1}, pluck="name"
		):
			frappe.throw(
				_("Disabled Item {0} cannot be used in BOMs.").format(
					", ".join(get_link_to_form("Item", item) for item in disabled_items)
				)
			)

	def check_recursion(self):
		"""Check whether recursion occurs in any bom"""
		bom_list = self.traverse_tree()
		child_items = frappe.get_all(
			"BOM Item",
			fields=["bom_no", "item_code"],
			filters={"parent": ("in", bom_list), "parenttype": "BOM"},
		)

		for item in child_items:
			self._check_item_recursion(item)

		if self.name in {d.bom_no for d in self.items}:
			self._throw_recursion_error(self.name)

	def _check_item_recursion(self, item):
		if self.name == item.bom_no:
			self._throw_recursion_error(self.name)
		if self.item == item.item_code and item.bom_no:
			# Same item but with different BOM should not be allowed.
			# Same item can appear recursively once as long as it doesn't have BOM.
			self._throw_recursion_error(item.bom_no, self.item)

	def _throw_recursion_error(self, bom_name, production_item=None):
		msg = _("BOM recursion: {1} cannot be parent or child of {0}").format(self.name, bom_name)
		if production_item and bom_name != self.name:
			msg += "<br><br>"
			msg += _(
				"Note: If you want to use the finished good {0} as a raw material, then enable the 'Do Not Explode' checkbox in the Items table against the same raw material."
			).format(bold(production_item))

		frappe.throw(
			msg,
			exc=BOMRecursionError,
		)

	def set_materials_based_on_operation_bom(self):
		if not self.track_semi_finished_goods:
			return

		for row in self.get("operations"):
			if row.bom_no and row.finished_good:
				self.add_materials_from_bom(
					row.finished_good,
					row.bom_no,
					row.idx,
					qty=row.finished_good_qty,
					replace=self.operation_bom_changed(row),
				)

	def operation_bom_changed(self, row):
		doc_before_save = self.get_doc_before_save()
		if not doc_before_save:
			return False

		old_row = next((d for d in doc_before_save.operations if d.name == row.name), None)
		if not old_row or old_row.bom_no == row.bom_no:
			return False

		return get_step_material_names(doc_before_save, old_row.idx) == get_step_material_names(self, row.idx)

	def remove_operation_materials(self, operation_row_id):
		self.set("items", [row for row in self.items if cint(row.operation_row_id) != cint(operation_row_id)])

	@frappe.whitelist()
	def add_raw_materials(self, operation_row_id: int, items: str | list):
		if isinstance(items, str):
			items = parse_json(items)

		for row in items:
			self._add_raw_material_row(operation_row_id, row)

		self.save()

	def _add_raw_material_row(self, operation_row_id, row):
		row = parse_json(row)

		row.update(_get_item_details(row.get("item_code")))
		row.operation_row_id = operation_row_id

		item_row = self.get_item_data(row.item_code, operation_row_id)

		if item_row:
			item_row.qty = row.get("qty")
		else:
			row.idx = None
			row.name = None
			row.do_not_explode = 1
			row.is_sub_assembly_item = self.is_sub_assembly_item(row.item_code)

			self.append("items", row)

	def is_sub_assembly_item(self, item_code):
		if not self.operations:
			return False

		for row in self.operations:
			if row.finished_good == item_code:
				return True

		return False

	def get_item_data(self, item_code, operation_row_id):
		for row in self.items:
			if row.item_code == item_code and cint(row.operation_row_id) == cint(operation_row_id):
				return row

	@frappe.whitelist()
	def add_materials_from_bom(
		self,
		finished_good: str,
		bom_no: str,
		operation_row_id: int,
		qty: float | None = None,
		replace: bool = False,
	):
		if not frappe.db.exists("BOM", {"item": finished_good, "name": bom_no, "docstatus": 1}):
			frappe.throw(_("BOM {0} not found for the item {1}").format(bom_no, finished_good))

		if replace:
			self.remove_operation_materials(operation_row_id)

		if self.items and not self.items[0].item_code:
			self.set("items", [])

		if not qty:
			qty = 1

		for row in self.items:
			if row.operation_row_id == operation_row_id:
				return

		bom_items = get_bom_items(bom_no, self.company, qty=qty, fetch_exploded=0)
		for row in bom_items:
			self._append_bom_material_row(row, operation_row_id)

	def _append_bom_material_row(self, row, operation_row_id):
		# get_bom_items returns the qty in stock UOM
		row.uom = row.stock_uom
		row.conversion_factor = 1
		row.operation_row_id = operation_row_id
		row.idx = None
		row.do_not_explode = 1
		row.is_sub_assembly_item = self.is_sub_assembly_item(row.item_code)

		self.append("items", row)

	def traverse_tree(self):
		"""Return this BOM and every descendant BOM. The whole sub-tree is fetched in one recursive
		CTE (frappe.qb) instead of a query-per-node walk; the only caller (check_recursion) uses the
		result purely as a membership set. Portable across postgres and mariadb 10.2+."""
		bom_item = frappe.qb.DocType("BOM Item")
		tree = frappe.qb.Table("bom_tree")

		seed = (
			frappe.qb.from_(bom_item)
			.select(bom_item.bom_no.as_("bom"))
			.where((bom_item.parent == self.name) & (bom_item.bom_no != "") & (bom_item.parenttype == "BOM"))
		)
		recursion = (
			frappe.qb.from_(bom_item)
			.join(tree)
			.on(bom_item.parent == tree.bom)
			.select(bom_item.bom_no)
			.where((bom_item.bom_no != "") & (bom_item.parenttype == "BOM"))
		)
		descendants = (
			frappe.qb.with_(seed + recursion, "bom_tree", recursive=True).from_(tree).select(tree.bom)
		).run(pluck=True)

		return [self.name, *descendants]

	def company_currency(self):
		return erpnext.get_company_currency(self.company)

	def validate_child_boms_on_reactivation(self):
		if not self.is_active or not self.has_value_changed("is_active"):
			return

		child_boms = {row.bom_no for row in self.items + self.operations if row.get("bom_no")}
		if not child_boms:
			return

		unusable = frappe.get_all(
			"BOM",
			filters={"name": ("in", list(child_boms))},
			or_filters={"is_active": 0, "docstatus": ("!=", 1)},
			pluck="name",
		)
		if unusable:
			frappe.throw(
				_("Cannot activate BOM {0} because sub-assembly BOMs {1} are not active").format(
					frappe.bold(self.name), ", ".join(frappe.bold(bom) for bom in unusable)
				)
			)

	def validate_bom_links(self):
		self.validate_child_boms_on_reactivation()
		if not self.is_active:
			bom = frappe.qb.DocType("BOM")
			for doctype in ("BOM Item", "BOM Operation"):
				child = frappe.qb.DocType(doctype)
				act_pbom = (
					frappe.qb.from_(child)
					.join(bom)
					.on(bom.name == child.parent)
					.select(child.parent)
					.where(
						(child.bom_no == self.name)
						& (child.docstatus == 1)
						& (child.parenttype == "BOM")
						& (bom.docstatus == 1)
						& (bom.is_active == 1)
					)
					.limit(1)
				).run()

				if act_pbom and act_pbom[0][0]:
					frappe.throw(_("Cannot deactivate or cancel BOM as it is linked with other BOMs"))

			if subcontracting_bom := frappe.db.exists(
				"Subcontracting BOM", {"finished_good_bom": self.name, "is_active": 1}
			):
				frappe.throw(
					_(
						"Cannot deactivate or cancel BOM as it is used in the active Subcontracting BOM {0}"
					).format(get_link_to_form("Subcontracting BOM", subcontracting_bom))
				)

	def validate_transfer_against(self):
		if not self.with_operations:
			self.transfer_material_against = "Work Order"
		if not self.transfer_material_against and not self.track_semi_finished_goods and not self.is_new():
			frappe.throw(
				_("Setting {0} is required").format(
					self.meta.get_translated_label("transfer_material_against")
				),
				title=_("Missing value"),
			)

	def set_routing_operations(self):
		self.validate_routing()
		if self.routing and self.with_operations and (not self.operations or self.is_routing_changed_alone()):
			self.set_operations_from_routing()
			self.set_operation_finished_goods()

	def is_routing_changed_alone(self):
		"""The routing changed but the operations are as last saved."""
		before_save = self.get_doc_before_save()
		if not before_save or before_save.routing == self.routing:
			return False

		return self.get_operation_values(before_save) == self.get_operation_values(self)

	@classmethod
	def get_operation_values(cls, doc):
		"""Caller-set operation values. Operating cost is recomputed on save, so it is left out."""
		fields = ["name", *(f for f in cls._get_routing_fields() if f != "operating_cost")]
		return [[cls.get_typed_value(row, field) for field in fields] for row in doc.operations]

	@staticmethod
	def get_typed_value(row, fieldname):
		"""Value cast to its field type and precision, so a string number or extra decimals are not an edit."""
		df = row.meta.get_field(fieldname)
		if not df:
			return row.get(fieldname)

		if df.fieldtype in ("Currency", "Float", "Percent"):
			return flt(row.get(fieldname), row.precision(fieldname))

		return cast(df.fieldtype, row.get(fieldname))

	def validate_routing(self):
		if not self.routing or not self.has_value_changed("routing"):
			return

		if frappe.db.get_value("Routing", self.routing, "disabled"):
			frappe.throw(_("Routing {0} is disabled").format(get_link_to_form("Routing", self.routing)))

	def validate_operations(self):
		if self.with_operations and not self.get("operations") and self.docstatus == 1:
			frappe.throw(_("Operations cannot be left blank"))

		if self.with_operations:
			for d in self.operations:
				self._validate_operation_row(d)

	def _validate_operation_row(self, d):
		if not d.description:
			d.description = frappe.db.get_value("Operation", d.operation, "description")
		if not d.batch_size or d.batch_size <= 0:
			d.batch_size = 1

		if not d.workstation and not d.workstation_type:
			frappe.throw(
				_("Row {0}: Workstation or Workstation Type is mandatory for an operation {1}").format(
					d.idx, d.operation
				)
			)
		if not d.time_in_mins or d.time_in_mins <= 0:
			frappe.throw(
				_("Row {0}: Operation time should be greater than 0 for operation {1}").format(
					d.idx, d.operation
				)
			)

	def get_tree_representation(self) -> BOMTree:
		"""Get a complete tree representation preserving order of child items."""
		return BOMTree(self.name)

	def set_process_loss_qty(self):
		self.process_loss_qty = flt(
			flt(self.quantity) * flt(self.process_loss_percentage) / 100, self.precision("process_loss_qty")
		)

		for item in self.secondary_items:
			item.process_loss_qty = get_secondary_process_loss_qty(item)

	def validate_uoms(self):
		self.validate_uom(self.item, self.uom, self.process_loss_percentage, self.process_loss_qty)
		for item in self.secondary_items:
			self.validate_uom(item.item_code, item.stock_uom, item.process_loss_per, item.process_loss_qty)

	def validate_uom(self, item_code, uom, process_loss_per, process_loss_qty):
		must_be_whole_number = frappe.get_value("UOM", uom, "must_be_whole_number")

		if process_loss_per and process_loss_per > 100:
			frappe.throw(_("Process Loss Percentage cannot be greater than 100"))

		if process_loss_qty and must_be_whole_number and process_loss_qty % 1 != 0:
			msg = _(
				"Item: {0} with Stock UOM: {1} cannot have fractional process loss qty as UOM {2} is a whole number."
			).format(frappe.bold(item_code), frappe.bold(uom), frappe.bold(uom))
			frappe.throw(msg, title=_("Invalid Process Loss Configuration"))

	def has_scrap_items(self):
		return any(
			d.get("secondary_item_type") == "Scrap" or d.get("valuation_type") == "Valuation Rate"
			for d in self.get("secondary_items")
		)

	def validate_bom_currency(self, item):
		return BOMCostingService(self).validate_bom_currency(item)

	def get_rm_rate(self, arg, notify=True):
		return BOMCostingService(self).get_rm_rate(arg, notify)

	@frappe.whitelist()
	def update_cost(
		self,
		update_parent: bool = True,
		from_child_bom: bool = False,
		update_hour_rate: bool = True,
		save: bool = True,
	):
		if cint(save) and not self.is_new():
			self.load_from_db()
			self.check_permission("write")

		return BOMCostingService(self).update_cost(
			update_parent=cint(update_parent) and cint(save),
			from_child_bom=from_child_bom,
			update_hour_rate=update_hour_rate,
			save=cint(save),
		)

	def update_parent_cost(self):
		return BOMCostingService(self).update_parent_cost()

	def get_bom_unitcost(self, bom_no):
		return BOMCostingService(self).get_bom_unitcost(bom_no)

	def calculate_cost(self, save_updates=False, update_hour_rate=False):
		return BOMCostingService(self).calculate_cost(save_updates, update_hour_rate)

	def calculate_op_cost(self, update_hour_rate=False):
		return BOMCostingService(self).calculate_op_cost(update_hour_rate)

	def update_rate_and_time(self, row, update_hour_rate=False):
		return BOMCostingService(self).update_rate_and_time(row, update_hour_rate)

	def calculate_rm_cost(self, save=False):
		return BOMCostingService(self).calculate_rm_cost(save)

	def calculate_secondary_items_costs(self, save=False):
		return BOMCostingService(self).calculate_secondary_items_costs(save)

	def calculate_exploded_cost(self):
		return BOMCostingService(self).calculate_exploded_cost()

	def update_exploded_items(self, save=True):
		return BOMExplodedItemsService(self).update_exploded_items(save)

	def get_exploded_items(self):
		return BOMExplodedItemsService(self).get_exploded_items()

	def add_to_cur_exploded_items(self, args):
		return BOMExplodedItemsService(self).add_to_cur_exploded_items(args)

	def get_child_exploded_items(self, bom_no, stock_qty, operation=None):
		return BOMExplodedItemsService(self).get_child_exploded_items(bom_no, stock_qty, operation)

	def add_exploded_items(self, save=True):
		return BOMExplodedItemsService(self).add_exploded_items(save)


def _get_bom_children(bom_no):
	children = frappe.cache().hget("bom_children", bom_no)
	if children is None:
		bom_item = frappe.qb.DocType("BOM Item")
		children = (
			frappe.qb.from_(bom_item)
			.select(bom_item.bom_no)
			.where((bom_item.parent == bom_no) & (bom_item.bom_no != "") & (bom_item.parenttype == "BOM"))
		).run(pluck=True)
		frappe.cache().hset("bom_children", bom_no, children)
	return children


def get_bom_item_rate(args, bom_doc):
	if bom_doc.rm_cost_as_per == "Valuation Rate":
		rate = get_valuation_rate(args) * (args.get("conversion_factor") or 1)
	elif bom_doc.rm_cost_as_per == "Last Purchase Rate":
		rate = (
			flt(args.get("last_purchase_rate"))
			or flt(frappe.db.get_value("Item", args["item_code"], "last_purchase_rate"))
		) * (args.get("conversion_factor") or 1)
	elif bom_doc.rm_cost_as_per == "Price List":
		rate = _get_price_list_item_rate(args, bom_doc)

	return flt(rate)


def _get_price_list_item_rate(args, bom_doc):
	if not bom_doc.buying_price_list:
		frappe.throw(_("Please select Price List"))

	ctx = frappe._dict(
		{
			"doctype": "BOM",
			"price_list": bom_doc.buying_price_list,
			"qty": args.get("qty") or 1,
			"uom": args.get("uom") or args.get("stock_uom"),
			"stock_uom": args.get("stock_uom"),
			"transaction_type": "buying",
			"company": bom_doc.company,
			"currency": bom_doc.currency,
			"transaction_date": today(),
			"conversion_rate": 1,  # Passed conversion rate as 1 purposefully, as conversion rate is applied at the end of the function
			"conversion_factor": args.get("conversion_factor") or 1,
			"plc_conversion_rate": 1,
			"ignore_party": True,
			"ignore_conversion_rate": True,
		}
	)
	item_doc = frappe.get_cached_doc("Item", args.get("item_code"))
	price_list_data = get_price_list_rate(ctx, item_doc)
	return price_list_data.price_list_rate


@frappe.whitelist()
def get_secondary_item_valuation_rate(item_code: str, company: str, warehouse: str | None = None) -> float:
	"""Company currency rate a Valuation Rate secondary item is costed at."""
	frappe.has_permission("BOM", "read", throw=True)
	return get_valuation_rate(
		{"item_code": item_code, "company": company, "warehouse": warehouse, "set_rate_based_on_warehouse": 1}
	)


def get_valuation_rate(data):
	"""
	1) Get average valuation rate from the scoping warehouse if one is passed
	   (source warehouse for raw materials, default target warehouse for secondary
	   items), else from all warehouses
	2) If no value, get last valuation rate from the company's SLE
	3) If no value, get valuation rate from Item
	"""
	item_code, company = data.get("item_code"), data.get("company")

	valuation_rate = _get_avg_valuation_rate_from_bins(item_code, company, data)

	# None: no Inventory Level, e.g. a source warehouse that never held the item
	if flt(valuation_rate) <= 0:
		valuation_rate = _get_last_valuation_rate_from_sle(item_code, company)

	if not valuation_rate:
		valuation_rate = frappe.db.get_value("Item", item_code, "valuation_rate")

	return flt(valuation_rate)


def _get_avg_valuation_rate_from_bins(item_code, company, data):
	from pypika import Case

	bin_table = frappe.qb.DocType("Inventory Level")
	wh_table = frappe.qb.DocType("Warehouse")
	item_valuation = (
		frappe.qb.from_(bin_table)
		.join(wh_table)
		.on(bin_table.warehouse == wh_table.name)
		.select(
			Case()
			.when(
				Count(bin_table.name) > 0,
				IfNull(Sum(bin_table.stock_value) / NullIf(Sum(bin_table.actual_qty), 0), 0.0),
			)
			.else_(None)
			.as_("valuation_rate")
		)
		.where((bin_table.item_code == item_code) & (wh_table.company == company))
	)

	warehouse = data.get("source_warehouse")
	if data.get("set_rate_based_on_warehouse") and data.get("warehouse"):
		warehouse = data.get("warehouse")

	if warehouse:
		item_valuation = item_valuation.where(bin_table.warehouse == warehouse)

	return item_valuation.run(as_dict=True)[0].get("valuation_rate")


def _get_last_valuation_rate_from_sle(item_code, company):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	last_val_rate = (
		frappe.qb.from_(sle)
		.select(sle.valuation_rate)
		.where(
			(sle.item_code == item_code)
			& (sle.company == company)
			& (sle.valuation_rate > 0)
			& (sle.is_cancelled == 0)
		)
		.orderby(sle.posting_datetime, order=frappe.qb.desc)
		.orderby(sle.creation, order=frappe.qb.desc)
		.limit(1)
	).run(as_dict=True)

	return flt(last_val_rate[0].get("valuation_rate")) if last_val_rate else 0


def get_step_material_names(bom, operation_row_id):
	return {row.name for row in bom.items if cint(row.operation_row_id) == cint(operation_row_id)}


def get_bom_items_as_dict(
	bom,
	company,
	qty=1,
	fetch_exploded=1,
	fetch_secondary_items=0,
	include_non_stock_items=False,
	fetch_qty_in_stock_uom=True,
	ignore_permissions=True,
):
	if not ignore_permissions:
		frappe.has_permission("BOM", "read", doc=bom, throw=True)

	item_dict = {}
	opts = frappe._dict(
		qty=qty,
		fetch_exploded=fetch_exploded,
		fetch_secondary_items=fetch_secondary_items,
		include_non_stock_items=include_non_stock_items,
		fetch_qty_in_stock_uom=fetch_qty_in_stock_uom,
		ignore_permissions=ignore_permissions,
	)

	items = _query_bom_items(bom, company, opts)

	for item in items:
		_add_bom_item_to_dict(item_dict, item, company, opts)

	_set_default_accounts_for_items(item_dict, company)

	return item_dict


def _query_bom_items(bom, company, opts):
	track_semi_finished_goods = frappe.get_cached_value("BOM", bom, "track_semi_finished_goods")
	if track_semi_finished_goods or opts.fetch_secondary_items:
		opts.fetch_exploded = 0

	# Did not use qty_consumed_per_unit in the query, as it leads to rounding loss
	t = _get_bom_item_tables(opts)
	query = _build_base_bom_items_query(bom, company, opts.qty, t)
	query, group_by = _add_bom_item_columns(query, t, bom, opts, track_semi_finished_goods)
	# qualify + aggregate idx: bare "idx" is ambiguous across the joined tables and isn't grouped
	# (idx is unique per BOM item, so Min() preserves the original ordering) — needed for postgres
	rows = query.groupby(*group_by).orderby(Min(t.bom_item.idx)).run(as_dict=True)

	if not opts.fetch_secondary_items:
		doctype = "BOM Explosion Item" if cint(opts.fetch_exploded) else "BOM Item"
		# key only on group-by columns that belong to the line table. stock_uom is grouped from Item
		# and can differ from the line's stored copy once an item's stock UOM is changed after the
		# BOM was submitted; keying on it would miss and blank the row. It is functionally dependent
		# on item_code anyway, so dropping it from the key loses nothing.
		keys = [field.name for field in group_by if field.table is t.bom_item]
		_apply_representative_lines(rows, doctype, bom, keys)

	return rows


def _line_columns_for(doctype):
	columns = ["description", "source_warehouse"]
	if doctype == "BOM Item":
		# uom only means something beside its own conversion_factor, so they travel together
		columns += ["uom", "conversion_factor"]
	return columns


def _apply_representative_lines(rows, doctype, bom, keys):
	"""Fill the line-level columns from a single real BOM line per group.

	They describe a line, not an item, so a BOM listing the same item more than once holds several
	values per group. Aggregating each independently can pair one line's description with another's
	warehouse -- or a uom with the wrong conversion_factor -- and Max() over text is a sort, which
	MariaDB (case-folding) and PostgreSQL (byte order) resolve differently. Take the first by idx.
	"""
	repeated = [row for row in rows if (row.pop("line_count", 1) or 1) > 1]
	if not repeated:
		return

	columns = _line_columns_for(doctype)
	representative = _representative_lines(doctype, bom, tuple(keys), tuple(columns))

	for row in repeated:
		line = representative.get(tuple(row.get(key) for key in keys))
		if not line:
			continue
		for column in columns:
			row[column] = line.get(column)


@request_cache
def _representative_lines(doctype, bom, keys, columns):
	"""Cached per request: get_bom_items_as_dict recurses through phantom BOMs, and the same
	sub-BOM is commonly reached more than once."""
	representative = {}
	for line in frappe.get_all(
		doctype,
		filters={"parent": bom, "parenttype": "BOM", "docstatus": ("<", 2)},
		fields=[*keys, *columns],
		order_by="idx",
	):
		representative.setdefault(tuple(line.get(key) for key in keys), line)

	return representative


def _get_bom_item_tables(opts):
	if cint(opts.fetch_exploded):
		bom_item = frappe.qb.DocType("BOM Explosion Item")
		qty_field_col = bom_item.stock_qty
	elif opts.fetch_secondary_items:
		bom_item = frappe.qb.DocType("BOM Secondary Item")
		qty_field_col = bom_item.stock_qty
	else:
		bom_item = frappe.qb.DocType("BOM Item")
		qty_field_col = bom_item.stock_qty if opts.fetch_qty_in_stock_uom else bom_item.qty

	return frappe._dict(
		bom_item=bom_item,
		qty_field_col=qty_field_col,
		bom_doc=frappe.qb.DocType("BOM"),
		item_doc=frappe.qb.DocType("Item"),
		item_default=frappe.qb.DocType("Item Default"),
	)


def _build_base_bom_items_query(bom, company, qty, t):
	return (
		frappe.qb.from_(t.bom_item)
		.join(t.bom_doc)
		.on(t.bom_item.parent == t.bom_doc.name)
		.join(t.item_doc)
		.on(t.item_doc.name == t.bom_item.item_code)
		.left_join(t.item_default)
		.on((t.item_default.parent == t.item_doc.name) & (t.item_default.company == company))
		.select(
			t.bom_item.item_code,
			# every non-grouped column here is functionally dependent on the grouped item_code
			# (item attributes / the single BOM's project / per-item Item Default), so Max()/Min()
			# returns the value MySQL picked arbitrarily while making the GROUP BY valid on postgres.
			Min(t.bom_item.idx).as_("idx"),
			Max(t.item_doc.item_name).as_("item_name"),
			(Sum(t.qty_field_col / IfNull(t.bom_doc.quantity, 1)) * qty).as_("qty"),
			(Sum(t.bom_item.stock_qty / IfNull(t.bom_doc.quantity, 1)) * qty).as_("stock_qty"),
			Max(t.item_doc.image).as_("image"),
			Max(t.bom_doc.project).as_("project"),
			Max(t.item_doc.stock_uom).as_("stock_uom"),
			Max(t.item_doc.item_group).as_("item_group"),
			Max(t.item_doc.allow_alternative_item).as_("allow_alternative_item"),
			Max(t.item_default.default_warehouse).as_("default_warehouse"),
			Max(t.item_default.expense_account).as_("expense_account"),
			Max(t.item_default.buying_cost_center).as_("cost_center"),
		)
		.where((t.bom_item.docstatus < 2) & (t.bom_doc.name == bom))
	)


def _add_bom_item_columns(query, t, bom, opts, track_semi_finished_goods):
	is_stock_item = cint(not opts.include_non_stock_items)
	stock_item_condition = t.item_doc.is_stock_item.isin([1, is_stock_item])
	if opts.fetch_secondary_items:
		return _add_secondary_item_columns(query, t, opts.qty, stock_item_condition)

	# BOM Item rate is per row UOM, while BOM Explosion Item rate is per stock UOM. Select the
	# matching quantity so a normal BOM row's conversion factor is not applied twice.
	qty_col = t.bom_item.stock_qty if cint(opts.fetch_exploded) else t.bom_item.qty
	amount_col = (Sum(qty_col / IfNull(t.bom_doc.quantity, 1) * t.bom_item.rate) * opts.qty).as_("amount")

	if cint(opts.fetch_exploded):
		return _add_exploded_item_columns(query, t, bom, amount_col, stock_item_condition)

	rate_col = t.bom_item.base_rate
	if opts.fetch_qty_in_stock_uom:
		rate_col = rate_col / IfNull(NullIf(t.bom_item.conversion_factor, 0), 1)

	return _add_normal_item_columns(
		query, t, amount_col, rate_col, stock_item_condition, track_semi_finished_goods
	)


def _add_exploded_item_columns(query, t, bom, amount_col, stock_item_condition):
	bom_item_table = frappe.qb.DocType("BOM Item")
	idx_subquery = (
		frappe.qb.from_(bom_item_table)
		.select(bom_item_table.idx)
		.where((bom_item_table.item_code == t.bom_item.item_code) & (bom_item_table.parent == bom))
		.limit(1)
	)

	# non-grouped columns are constant per grouped item_code -> Max() preserves the value while
	# keeping the GROUP BY postgres-valid; the correlated idx subquery references only item_code
	# (a grouped column) so it stays valid and still overrides the explosion idx for display.
	query = query.select(
		Max(t.bom_item.description).as_("description"),
		Max(t.bom_item.source_warehouse).as_("source_warehouse"),
		Count(t.bom_item.name).distinct().as_("line_count"),
		Max(t.bom_item.operation).as_("operation"),
		Max(t.bom_item.include_item_in_manufacturing).as_("include_item_in_manufacturing"),
		Max(t.bom_item.rate).as_("rate"),
		Max(t.bom_item.sourced_by_supplier).as_("sourced_by_supplier"),
		amount_col,
		idx_subquery.as_("idx"),
	).where(stock_item_condition)

	return query, [t.bom_item.item_code, t.item_doc.stock_uom, t.bom_item.operation]


def _add_secondary_item_columns(query, t, qty, stock_item_condition):
	# grouped by (item_code, secondary_item_type), which the BOM keeps unique, so every Max()
	# below returns the single grouped row's own value while keeping the GROUP BY valid on
	# postgres.
	query = query.select(
		Max(t.item_doc.description).as_("description"),
		Max(t.bom_item.cost_allocation_per).as_("cost_allocation_per"),
		(Sum(t.bom_item.process_loss_qty / IfNull(t.bom_doc.quantity, 1)) * qty).as_("process_loss_qty"),
		t.bom_item.secondary_item_type,
		Max(t.bom_item.name).as_("name"),
	).where(stock_item_condition)

	return query, [t.bom_item.item_code, t.bom_item.secondary_item_type]


def _add_normal_item_columns(query, t, amount_col, rate_col, stock_item_condition, track_semi_finished_goods):
	# Grouped also by bom_no/is_phantom_item: the pair MUST come from the same BOM Item row --
	# _add_bom_item_to_dict recurses into bom_no when is_phantom_item is set, so independent Max()
	# per column could pair one line's phantom flag with another line's bom_no and explode the
	# wrong sub-BOM (same fix as sub_assembly_queries). The remaining non-grouped columns are
	# constant per grouped item_code (+operation/operation_row_id) -> Max() keeps the GROUP BY
	# valid on postgres while returning the value MySQL picked arbitrarily.
	# rate_col is base_rate, per stock UOM when the qty is in stock UOM.
	query = query.select(
		Max(t.bom_item.description).as_("description"),
		Max(t.bom_item.source_warehouse).as_("source_warehouse"),
		Count(t.bom_item.name).distinct().as_("line_count"),
		Max(t.bom_item.operation).as_("operation"),
		Max(t.bom_item.include_item_in_manufacturing).as_("include_item_in_manufacturing"),
		Max(t.bom_item.sourced_by_supplier).as_("sourced_by_supplier"),
		Max(t.bom_item.uom).as_("uom"),
		Max(t.bom_item.conversion_factor).as_("conversion_factor"),
		amount_col,
		Max(rate_col).as_("rate"),
		Max(t.bom_item.operation_row_id).as_("operation_row_id"),
		t.bom_item.is_phantom_item,
		t.bom_item.bom_no,
	).where(stock_item_condition | (t.bom_item.is_phantom_item == 1))

	if track_semi_finished_goods:
		group_by = [t.bom_item.item_code, t.bom_item.operation_row_id, t.item_doc.stock_uom]
	else:
		group_by = [t.bom_item.item_code, t.item_doc.stock_uom, t.bom_item.operation]
	group_by += [t.bom_item.bom_no, t.bom_item.is_phantom_item]

	return query, group_by


def _add_bom_item_to_dict(item_dict, item, company, opts):
	key = item.item_code
	if opts.fetch_secondary_items:
		key = (item.item_code, item.secondary_item_type or "")

	if item.operation_row_id:
		key = (item.item_code, item.operation_row_id)

	if item.operation:
		key = (item.item_code, item.operation)

	stock_qty = item.pop("stock_qty")
	if item.get("is_phantom_item"):
		_merge_phantom_bom_items(item_dict, item, stock_qty, company, opts)
	elif key in item_dict:
		item_dict[key]["qty"] += flt(item.qty)
	else:
		item_dict[key] = item


def _merge_phantom_bom_items(item_dict, item, stock_qty, company, opts):
	data = get_bom_items_as_dict(
		item.get("bom_no"),
		company,
		qty=stock_qty,
		fetch_exploded=opts.fetch_exploded,
		fetch_secondary_items=opts.fetch_secondary_items,
		include_non_stock_items=opts.include_non_stock_items,
		fetch_qty_in_stock_uom=opts.fetch_qty_in_stock_uom,
		ignore_permissions=opts.ignore_permissions,
	)

	for k, v in data.items():
		if item_dict.get(k):
			item_dict[k]["qty"] += flt(v.qty)
		else:
			item_dict[k] = v


def _set_default_accounts_for_items(item_dict, company):
	fields = [
		["Account", "expense_account"],
		["Cost Center", "cost_center"],
		["Warehouse", "default_warehouse"],
	]

	company_of = {}
	for d in fields:
		names = {item_details.get(d[1]) for item_details in item_dict.values() if item_details.get(d[1])}
		company_of[d[0]] = (
			{
				r.name: r.company
				for r in frappe.get_all(
					d[0], filters={"name": ("in", list(names))}, fields=["name", "company"]
				)
			}
			if names
			else {}
		)

	for item, item_details in item_dict.items():
		for d in fields:
			company_in_record = company_of[d[0]].get(item_details.get(d[1]))
			if not item_details.get(d[1]) or (company_in_record and company != company_in_record):
				item_dict[item][d[1]] = _get_company_fallback(company, d[0])


def _get_company_fallback(company, doctype):
	# A work order without a company asks for the BOM items with an empty company
	if not company:
		return None

	if doctype == "Account":
		return get_default_account(company, STOCK_ADJUSTMENT)

	if doctype == "Cost Center":
		return frappe.get_cached_value("Company", company, "cost_center")

	return None


@frappe.whitelist()
def get_bom_items(bom: str, company: str, qty: float = 1, fetch_exploded: int = 1):
	frappe.has_permission("BOM", "read", doc=bom, throw=True)

	items = get_bom_items_as_dict(
		bom, company, qty, fetch_exploded, include_non_stock_items=True, ignore_permissions=False
	).values()
	items = list(items)
	items.sort(key=lambda item: item.item_code)
	return items


def validate_bom_no(item, bom_no):
	"""Validate BOM No of sub-contracted items"""
	bom = get_usable_bom(bom_no)
	if item and not _bom_contains_item(bom, item):
		frappe.throw(_("BOM {0} does not belong to Item {1}").format(bom_no, item))


def validate_production_bom(item, bom_no):
	"""Validate that the BOM manufactures the item or its template."""
	bom = get_usable_bom(bom_no)
	if not _bom_produces_item(bom, item):
		frappe.throw(_("BOM {0} does not belong to Item {1}").format(bom_no, item))


def get_usable_bom(bom_no):
	bom = frappe.get_doc("BOM", bom_no)
	if not bom.is_active:
		frappe.throw(_("BOM {0} must be active").format(bom_no))
	if bom.docstatus != 1:
		if not frappe.in_test:
			frappe.throw(_("BOM {0} must be submitted").format(bom_no))
	return bom


def _bom_contains_item(bom, item):
	item_lower = item.lower()
	for d in bom.items:
		if d.item_code.lower() == item_lower:
			return True
	for d in bom.secondary_items:
		if d.item_code.lower() == item_lower:
			return True

	return _bom_produces_item(bom, item)


def _bom_produces_item(bom, item):
	item_lower = item.lower()
	# Use the original-cased `item` for the Item lookup: names are case-sensitive on Postgres,
	# so a lowercased name would miss the record and drop the variant->template BOM match.
	return (
		bom.item.lower() == item_lower
		or bom.item.lower() == cstr(frappe.db.get_value("Item", item, "variant_of")).lower()
	)


def get_backflush_based_on(*bom_nos):
	for bom_no in filter(None, bom_nos):
		if backflush_based_on := frappe.db.get_value("BOM", bom_no, "backflush_based_on"):
			return backflush_based_on

	return frappe.db.get_single_value("Manufacturing Settings", "backflush_raw_materials_based_on")
