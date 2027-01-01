# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import functools
import re
from collections import defaultdict, deque
from operator import itemgetter

import frappe
from frappe import _, bold
from frappe.core.doctype.version.version import get_diff
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Field
from frappe.query_builder.functions import Count, IfNull, Sum
from frappe.utils import cast, cint, cstr, flt, get_link_to_form, parse_json, today
from frappe.website.website_generator import WebsiteGenerator

import erpnext
from erpnext.setup.utils import get_exchange_rate
from erpnext.stock.doctype.item.item import _get_item_details
from erpnext.stock.get_item_details import ItemDetailsCtx, get_conversion_factor, get_price_list_rate

form_grid_templates = {"items": "templates/form_grid/item_grid.html"}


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
		description: DF.SmallText | None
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
		set_rate_of_sub_assembly_item_based_on_bom: DF.Check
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

		prefix = self.doctype
		suffix = "%.3i" % index  # convert index to string (1 -> "001")
		bom_name = f"{prefix}-{self.item}-{suffix}"

		if len(bom_name) <= 140:
			name = bom_name
		else:
			# since max characters for name is 140, remove enough characters from the
			# item name to fit the prefix, suffix and the separators
			truncated_length = 140 - (len(prefix) + len(suffix) + 2)
			truncated_item_name = self.item[:truncated_length]
			# if a partial word is found after truncate, remove the extra characters
			truncated_item_name = truncated_item_name.rsplit(" ", 1)[0]
			name = f"{prefix}-{truncated_item_name}-{suffix}"

		if frappe.db.exists("BOM", name):
			existing_boms = frappe.get_all(
				"BOM", filters={"name": ("like", search_key), "amended_from": ["is", "not set"]}, pluck="name"
			)

			index = self.get_index_for_bom(existing_boms)
			suffix = "%.3i" % index
			name = f"{prefix}-{self.item}-{suffix}"

		self.name = name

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
		self.set_process_loss_qty()
		self.validate_uoms()
		self.set_default_uom()
		self.validate_semi_finished_goods()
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

		if frappe.get_cached_value("Company", self.company, "default_operating_cost_account"):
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
		if self.routing:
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
	def get_bom_material_detail(self, args=None):
		"""Get raw material details like uom, desc and rate"""
		if not args:
			args = frappe.form_dict.get("args")

		if isinstance(args, str):
			import json

			args = json.loads(args)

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

	def validate_bom_currency(self, item):
		if item.get("bom_no") and frappe.db.get_value("BOM", item.get("bom_no"), "currency") != self.currency:
			frappe.throw(
				_("Row {0}: Currency of the BOM #{1} should be equal to the selected currency {2}").format(
					item.idx, item.bom_no, self.currency
				)
			)

	def get_rm_rate(self, arg, notify=True):
		"""Get raw material rate as per selected method, if bom exists takes bom cost"""
		rate = 0
		if not self.rm_cost_as_per:
			self.rm_cost_as_per = "Valuation Rate"

		if arg and arg.get("force_valuation_rate"):
			# Valuation Rate secondary items ignore the BOM's rm_cost_as_per method:
			# bin-average valuation like the raw materials, scoped to the default
			# target warehouse when set.
			rate = get_valuation_rate(arg)
		elif arg:
			# Customer Provided parts and Supplier sourced parts will have zero rate
			if not frappe.db.get_value("Item", arg["item_code"], "is_customer_provided_item") and not arg.get(
				"sourced_by_supplier"
			):
				if arg.get("bom_no") and (
					self.set_rate_of_sub_assembly_item_based_on_bom or arg.get("is_phantom_item")
				):
					rate = flt(self.get_bom_unitcost(arg["bom_no"])) * (arg.get("conversion_factor") or 1)
				else:
					rate = get_bom_item_rate(arg, self)
					if self.rm_cost_as_per == "Price List":
						rate = flt(rate) * flt(self.plc_conversion_rate or 1)

					if not rate:
						if self.rm_cost_as_per == "Price List":
							frappe.msgprint(
								_("Price not found for item {0} in price list {1}").format(
									arg["item_code"], self.buying_price_list
								),
								alert=True,
							)
						elif notify:
							frappe.msgprint(
								_("{0} not found for item {1}").format(self.rm_cost_as_per, arg["item_code"]),
								alert=True,
							)
		return flt(rate) / (self.conversion_rate or 1)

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

		self._update_cost(
			update_parent=cint(update_parent) and cint(save),
			from_child_bom=from_child_bom,
			update_hour_rate=update_hour_rate,
			save=cint(save),
		)

	def _update_cost(self, update_parent=True, from_child_bom=False, update_hour_rate=True, save=True):
		if self.docstatus == 2:
			return

		self.flags.cost_updated = False
		existing_costs = (self.total_cost, self.base_total_cost)

		if self.docstatus == 1:
			self.flags.ignore_validate_update_after_submit = True

		self.set_plc_conversion_rate()
		self.calculate_cost(save_updates=save, update_hour_rate=update_hour_rate)

		if save:
			self.db_update()

		if update_parent and (self.total_cost, self.base_total_cost) != existing_costs:
			self.update_parent_boms()

		if not from_child_bom:
			msg = "Cost Updated"
			if not self.flags.cost_updated:
				msg = "No changes in cost found"

			frappe.msgprint(_(msg), alert=True)

	def update_parent_boms(self):
		bom_item = frappe.qb.DocType("BOM Item")
		parent_boms = (
			frappe.qb.from_(bom_item)
			.select(bom_item.parent)
			.distinct()
			.where(
				(bom_item.bom_no == self.name) & (bom_item.docstatus == 1) & (bom_item.parenttype == "BOM")
			)
		).run(pluck=True)

		for bom in parent_boms:
			frappe.get_doc("BOM", bom)._update_cost(from_child_bom=True)

	def update_parent_cost(self):
		if self.total_cost:
			cost = self.total_cost / get_good_qty(self)

			bom_item = frappe.qb.DocType("BOM Item")
			(
				frappe.qb.update(bom_item)
				.set(bom_item.rate, cost)
				.set(bom_item.amount, bom_item.stock_qty * cost)
				.where(
					(bom_item.bom_no == self.name) & (bom_item.docstatus < 2) & (bom_item.parenttype == "BOM")
				)
			).run()

	def get_bom_unitcost(self, bom_no):
		bom_table = frappe.qb.DocType("BOM")
		bom = (
			frappe.qb.from_(bom_table)
			.select(bom_table.base_total_cost, bom_table.quantity, bom_table.process_loss_qty)
			.where((bom_table.is_active == 1) & (bom_table.name == bom_no))
		).run(as_dict=1)
		return flt(bom[0].base_total_cost) / get_good_qty(bom[0]) if bom else 0

	def manage_default_bom(self):
		"""Uncheck others if current one is selected as default or
		check the current one as default if it the only bom for the selected item,
		update default bom in item master
		"""
		if self.is_default and self.is_active:
			from frappe.model.utils import set_default

			set_default(self, "item")
			item = frappe.get_doc("Item", self.item)
			if item.default_bom != self.name:
				frappe.db.set_value("Item", self.item, "default_bom", self.name)
		elif (
			not frappe.db.exists(dict(doctype="BOM", docstatus=1, item=self.item, is_default=1))
			and self.is_active
		):
			self.db_set("is_default", 1)
			frappe.db.set_value("Item", self.item, "default_bom", self.name)
		else:
			self._unset_default_bom()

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
					"'Set Component Quantities Based On Percentage' cannot be used together with 'Track Semi Finished Goods', as the component rows are derived from the operation BOMs."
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

	def check_recursion(self, bom_list=None):
		"""Check whether recursion occurs in any bom"""

		def _throw_error(bom_name, production_item=None):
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

		bom_list = self.traverse_tree()
		child_items = frappe.get_all(
			"BOM Item",
			fields=["bom_no", "item_code"],
			filters={"parent": ("in", bom_list), "parenttype": "BOM"},
		)

		for item in child_items:
			if self.name == item.bom_no:
				_throw_error(self.name)
			if self.item == item.item_code and item.bom_no:
				# Same item but with different BOM should not be allowed.
				# Same item can appear recursively once as long as it doesn't have BOM.
				_throw_error(item.bom_no, self.item)

		if self.name in {d.bom_no for d in self.items}:
			_throw_error(self.name)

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
	def add_raw_materials(self, operation_row_id: str | int, items: str | list[dict]) -> None:
		if isinstance(items, str):
			items = parse_json(items)

		for row in items:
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

		self.save()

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
			# get_bom_items returns the qty in stock UOM
			row.uom = row.stock_uom
			row.conversion_factor = 1
			row.operation_row_id = operation_row_id
			row.idx = None
			row.do_not_explode = 1
			row.is_sub_assembly_item = self.is_sub_assembly_item(row.item_code)

			self.append("items", row)

	def traverse_tree(self, bom_list=None):
		def _get_children(bom_no):
			children = frappe.cache().hget("bom_children", bom_no)
			if children is None:
				children = frappe.db.sql_list(
					"""SELECT `bom_no` FROM `tabBOM Item`
					WHERE `parent`=%s AND `bom_no`!='' AND `parenttype`='BOM'""",
					bom_no,
				)
				frappe.cache().hset("bom_children", bom_no, children)
			return children

		count = 0
		if not bom_list:
			bom_list = []

		if self.name not in bom_list:
			bom_list.append(self.name)

		while count < len(bom_list):
			for child_bom in _get_children(bom_list[count]):
				if child_bom not in bom_list:
					bom_list.append(child_bom)
			count += 1
		bom_list.reverse()
		return bom_list

	def calculate_cost(self, save_updates=False, update_hour_rate=False):
		"""Calculate bom totals"""
		self.calculate_op_cost(update_hour_rate, save=save_updates)
		self.calculate_rm_cost(save=save_updates)
		self.calculate_secondary_items_costs(save=save_updates)
		self.set_fg_cost_allocation()
		if save_updates:
			# not via doc event, table is not regenerated and needs updation
			self.calculate_exploded_cost()

		old_cost = self.total_cost

		self.total_cost = self.operating_cost + self.raw_material_cost - self.secondary_items_cost
		self.base_total_cost = flt(
			self.base_operating_cost + self.base_raw_material_cost - self.base_secondary_items_cost,
			self.precision("base_total_cost"),
		)

		if self.total_cost != old_cost:
			self.flags.cost_updated = True

	def calculate_op_cost(self, update_hour_rate=False, save=True):
		"""Update workstation rate and calculates totals"""
		self.operating_cost = 0
		self.base_operating_cost = 0
		if self.get("with_operations"):
			for d in self.get("operations"):
				if d.workstation or d.workstation_type:
					self.update_rate_and_time(d, update_hour_rate, save)

				operating_cost = d.operating_cost
				base_operating_cost = d.base_operating_cost
				if is_costed_per_batch(d):
					operating_cost = flt(d.cost_per_unit) * flt(self.quantity)
					base_operating_cost = flt(d.base_cost_per_unit) * flt(self.quantity)

				self.operating_cost += flt(operating_cost)
				self.base_operating_cost += flt(base_operating_cost)

		elif self.get("fg_based_operating_cost"):
			total_operating_cost = flt(self.get("quantity")) * flt(
				self.get("operating_cost_per_bom_quantity")
			)
			self.operating_cost = total_operating_cost
			self.base_operating_cost = total_operating_cost * self.conversion_rate

		self.base_operating_cost = flt(self.base_operating_cost, self.precision("base_operating_cost"))

	def update_rate_and_time(self, row, update_hour_rate=False, save=True):
		self.update_stale_hour_rate(row)

		if not row.hour_rate or update_hour_rate:
			hour_rate = 0
			if row.workstation:
				hour_rate = flt(frappe.get_cached_value("Workstation", row.workstation, "hour_rate"))
			elif row.workstation_type:
				hour_rate = flt(
					frappe.get_cached_value("Workstation Type", row.workstation_type, "hour_rate")
				)

			if hour_rate:
				row.hour_rate = flt(hour_rate / (flt(self.conversion_rate) or 1), row.precision("hour_rate"))

		row.base_hour_rate = flt(
			flt(row.hour_rate) * flt(self.conversion_rate), row.precision("base_hour_rate")
		)

		if row.time_in_mins:
			row.operating_cost = flt(row.hour_rate) * flt(row.time_in_mins) / 60.0
			base_operating_cost = flt(row.operating_cost) * flt(self.conversion_rate)
			row.base_operating_cost = flt(base_operating_cost, row.precision("base_operating_cost"))
			row.cost_per_unit = row.operating_cost / (row.batch_size or 1.0)
			row.base_cost_per_unit = base_operating_cost / (row.batch_size or 1.0)

		if update_hour_rate and save:
			row.db_update()

	def update_stale_hour_rate(self, row):
		"""Workstation or conversion rate changed but the hour rate did not, e.g. through the API."""
		before = self.get_doc_before_save()
		previous = before and before.get("operations", {"name": row.name})
		if not previous or flt(previous[0].hour_rate) != flt(row.hour_rate):
			return

		old_rate, new_rate = flt(before.conversion_rate), flt(self.conversion_rate)
		if any(
			cstr(previous[0].get(field)) != cstr(row.get(field))
			for field in ("workstation", "workstation_type")
		):
			row.hour_rate = 0
		elif old_rate and new_rate and old_rate != new_rate:
			# keeps the rate in company currency, also a manual one
			row.hour_rate = flt(flt(row.hour_rate) * old_rate / new_rate, row.precision("hour_rate"))

	def calculate_rm_cost(self, save=False):
		"""Fetch RM rate as per today's valuation rate and calculate totals"""

		total_rm_cost = 0
		base_total_rm_cost = 0
		made_by_operation = self.get_semi_finished_goods()

		for d in self.get("items"):
			old_rate, old_base_amount = d.rate, d.base_amount
			if d.is_stock_item or d.is_phantom_item:
				d.rate = self.get_rm_rate(
					{
						"company": self.company,
						"item_code": d.item_code,
						"bom_no": d.bom_no,
						"qty": d.qty,
						"uom": d.uom,
						"stock_uom": d.stock_uom,
						"conversion_factor": d.conversion_factor,
						"sourced_by_supplier": d.sourced_by_supplier,
						"is_phantom_item": d.is_phantom_item,
						"source_warehouse": d.source_warehouse or self.default_source_warehouse,
					},
					notify=False,
				)

			d.base_rate = flt(d.rate) * flt(self.conversion_rate)
			d.amount = flt(
				flt(d.rate, d.precision("rate")) * flt(d.qty, d.precision("qty")), d.precision("amount")
			)
			d.base_amount = flt(d.amount * flt(self.conversion_rate), d.precision("base_amount"))
			d.qty_consumed_per_unit = flt(d.stock_qty, d.precision("stock_qty")) / flt(
				self.quantity, self.precision("quantity")
			)

			made_by = made_by_operation.get(d.item_code)
			if not made_by or made_by >= cint(d.operation_row_id):
				total_rm_cost += d.amount
				base_total_rm_cost += d.base_amount
			if save and (old_rate != d.rate or old_base_amount != d.base_amount):
				d.db_update()

		self.raw_material_cost = total_rm_cost
		self.base_raw_material_cost = flt(base_total_rm_cost, self.precision("base_raw_material_cost"))

	def get_semi_finished_goods(self) -> dict[str, int]:
		"""The first operation that makes each semi-finished good. A later operation that consumes
		it adds no cost, because the materials of that operation already carry it."""
		if not self.track_semi_finished_goods:
			return {}

		made_by = {}
		for row in self.operations:
			if row.finished_good and not row.is_final_finished_good:
				made_by.setdefault(row.finished_good, row.idx)

		return made_by

	def calculate_secondary_items_costs(self, save=False):
		"""Valuation Rate and Manual rows carry their own cost, deducted from the raw
		material cost; the % of Component Cost rows split the remainder by their percentage."""
		total_sm_cost = 0
		base_total_sm_cost = 0
		precision = self.precision("raw_material_cost")
		allocation_basis = flt(self.raw_material_cost) - self._set_own_cost_secondary_items(precision, save)

		for d in self.get("secondary_items"):
			if d.valuation_type not in ("Valuation Rate", "Manual"):
				d.cost = flt(allocation_basis * (flt(d.cost_allocation_per) / 100), precision)
				d.base_cost = flt(d.cost * self.conversion_rate, precision)
				if save:
					d.db_update()

			total_sm_cost += d.cost
			base_total_sm_cost += d.base_cost

		self.secondary_items_cost = total_sm_cost
		self.base_secondary_items_cost = base_total_sm_cost

	def _set_own_cost_secondary_items(self, precision, save) -> float:
		"""Cost of the rows valued on their own: fetched for Valuation Rate, kept for Manual."""
		total = 0.0
		for d in self.get("secondary_items"):
			if d.valuation_type == "Valuation Rate":
				rate = self.get_rm_rate(self._secondary_item_rate_args(d))
				# set here too, so Update Cost saves the loss the cost is net of
				d.process_loss_qty = get_secondary_process_loss_qty(d)
				d.cost = flt(flt(rate) * (flt(d.stock_qty) - d.process_loss_qty), precision)
			elif d.valuation_type == "Manual":
				d.cost = flt(d.cost, precision)
			else:
				continue

			d.base_cost = flt(d.cost * self.conversion_rate, precision)
			total += d.cost
			if save:
				d.db_update()

		return total

	def _secondary_item_rate_args(self, d):
		return {
			"item_code": d.item_code,
			"company": self.company,
			"warehouse": self.default_target_warehouse,
			"set_rate_based_on_warehouse": 1,
			"force_valuation_rate": 1,
		}

	def calculate_exploded_cost(self):
		"Set exploded row cost from the BOM rows and sub-assembly BOMs."
		self.get_exploded_items()

		for row in self.get("exploded_items"):
			old_rate = flt(row.rate)
			current = self.cur_exploded_items.get(self.get_key(row))
			row.rate = current.rate if current else 0
			row.amount = flt(row.stock_qty) * flt(row.rate)

			if old_rate != row.rate:
				# Only db_update if changed
				row.db_update()

	def update_exploded_items(self, save=True):
		"""Update Flat BOM, following will be correct data"""
		self.get_exploded_items()
		self.add_exploded_items(save=save)

	def get_exploded_items(self):
		"""Get all raw materials including items from child bom"""
		self.cur_exploded_items = {}
		for d in self.get("items"):
			if d.bom_no:
				self.get_child_exploded_items(d.bom_no, d.stock_qty, d.operation)
			elif d.item_code:
				self.add_to_cur_exploded_items(
					frappe._dict(
						{
							"item_code": d.item_code,
							"item_name": d.item_name,
							"operation": d.operation,
							"is_sub_assembly_item": d.is_sub_assembly_item,
							"source_warehouse": d.source_warehouse,
							"description": d.description,
							"image": d.image,
							"stock_uom": d.stock_uom,
							"stock_qty": flt(d.stock_qty),
							"rate": flt(d.base_rate) / (flt(d.conversion_factor) or 1.0),
							"include_item_in_manufacturing": d.include_item_in_manufacturing,
							"sourced_by_supplier": d.sourced_by_supplier,
						}
					)
				)

	def company_currency(self):
		return erpnext.get_company_currency(self.company)

	@staticmethod
	def get_key(row):
		return (row.item_code, row.operation) if row.operation else row.item_code

	def add_to_cur_exploded_items(self, args):
		key = self.get_key(args)
		existing = self.cur_exploded_items.get(key)
		if not existing:
			self.cur_exploded_items[key] = args
			return

		# the same item at another rate, e.g. from a sub-assembly: merge at the weighted rate
		amount = flt(existing.stock_qty) * flt(existing.rate) + flt(args.stock_qty) * flt(args.rate)
		existing.stock_qty += args.stock_qty
		existing.rate = amount / existing.stock_qty

	def get_child_exploded_items(self, bom_no, stock_qty, operation=None):
		"""Add all items from Flat BOM of child BOM"""
		# Did not use qty_consumed_per_unit in the query, as it leads to rounding loss
		child_fb_items = frappe.db.sql(
			"""
			SELECT
				bom_item.item_code,
				bom_item.item_name,
				bom_item.description,
				bom_item.source_warehouse,
				bom_item.operation,
				bom_item.is_sub_assembly_item,
				bom_item.stock_uom,
				bom_item.stock_qty,
				bom_item.rate,
				bom_item.include_item_in_manufacturing,
				bom_item.sourced_by_supplier,
				bom.quantity,
				bom.process_loss_qty,
				bom.is_phantom_bom
			FROM `tabBOM Explosion Item` bom_item, `tabBOM` bom
			WHERE
				bom_item.parent = bom.name
				AND bom.name = %s
				AND bom.docstatus = 1
		""",
			bom_no,
			as_dict=1,
		)

		for d in child_fb_items:
			d.qty_consumed_per_unit = flt(d.stock_qty) / get_exploded_good_qty(d)
			self.add_to_cur_exploded_items(
				frappe._dict(
					{
						"item_code": d["item_code"],
						"item_name": d["item_name"],
						"source_warehouse": d["source_warehouse"],
						"operation": d["operation"] or operation,
						"description": d["description"],
						"stock_uom": d["stock_uom"],
						"stock_qty": d["qty_consumed_per_unit"] * stock_qty,
						"rate": flt(d["rate"]),
						"include_item_in_manufacturing": d.get("include_item_in_manufacturing", 0),
						"sourced_by_supplier": d.get("sourced_by_supplier", 0),
						"is_sub_assembly_item": d.get("is_sub_assembly_item", 0),
					}
				)
			)

	def add_exploded_items(self, save=True):
		"Add items to Flat BOM table"
		self.set("exploded_items", [])

		if save:
			frappe.db.sql("""delete from `tabBOM Explosion Item` where parent=%s""", self.name)

		for d in sorted(self.cur_exploded_items, key=itemgetter(0)):
			ch = self.append("exploded_items", {})
			for i in self.cur_exploded_items[d].keys():
				ch.set(i, self.cur_exploded_items[d][i])
			ch.amount = flt(ch.stock_qty) * flt(ch.rate)
			ch.qty_consumed_per_unit = flt(ch.stock_qty) / flt(self.quantity)
			ch.docstatus = self.docstatus

			if save:
				ch.db_insert()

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
				_("Setting {0} is required").format(_(self.meta.get_label("transfer_material_against"))),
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
				if not d.description:
					d.description = frappe.db.get_value("Operation", d.operation, "description")
				if not d.batch_size or d.batch_size <= 0:
					d.batch_size = 1

				if not d.workstation and not d.workstation_type:
					frappe.throw(
						_(
							"Row {0}: Workstation or Workstation Type is mandatory for an operation {1}"
						).format(d.idx, d.operation)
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
			msg = f"Item: {frappe.bold(item_code)} with Stock UOM: {frappe.bold(uom)} can't have fractional process loss qty as UOM {frappe.bold(uom)} is a whole Number."
			frappe.throw(msg, title=_("Invalid Process Loss Configuration"))

	def has_scrap_items(self):
		return any(
			d.get("secondary_item_type") == "Scrap" or d.get("valuation_type") == "Valuation Rate"
			for d in self.get("secondary_items")
		)


def get_bom_item_rate(args, bom_doc):
	if bom_doc.rm_cost_as_per == "Valuation Rate":
		rate = get_valuation_rate(args) * (args.get("conversion_factor") or 1)
	elif bom_doc.rm_cost_as_per == "Last Purchase Rate":
		rate = (
			flt(args.get("last_purchase_rate"))
			or flt(frappe.db.get_value("Item", args["item_code"], "last_purchase_rate"))
		) * (args.get("conversion_factor") or 1)
	elif bom_doc.rm_cost_as_per == "Price List":
		if not bom_doc.buying_price_list:
			frappe.throw(_("Please select Price List"))
		ctx = ItemDetailsCtx(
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
		rate = price_list_data.price_list_rate

	return flt(rate)


@frappe.whitelist()
def get_secondary_item_valuation_rate(item_code: str, company: str, warehouse: str | None = None) -> float:
	"""Company currency rate a Valuation Rate secondary item is costed at."""
	frappe.has_permission("BOM", "read", throw=True)
	return get_valuation_rate(
		{"item_code": item_code, "company": company, "warehouse": warehouse, "set_rate_based_on_warehouse": 1}
	)


def is_costed_per_batch(row) -> bool:
	"""As in the Work Order: never for fixed time, always for a batch based Operation."""
	return not row.fixed_time and bool(
		row.set_cost_based_on_bom_qty
		or frappe.get_cached_value("Operation", row.operation, "create_job_card_based_on_batch_size")
	)


def get_valuation_rate(data):
	"""
	1) Get average valuation rate from all warehouses
	2) If no value, get last valuation rate from the company's SLE
	3) If no value, get valuation rate from Item
	"""
	from pypika import Case

	item_code, company = data.get("item_code"), data.get("company")
	valuation_rate = 0.0

	bin_table = frappe.qb.DocType("Bin")
	wh_table = frappe.qb.DocType("Warehouse")
	item_valuation = (
		frappe.qb.from_(bin_table)
		.join(wh_table)
		.on(bin_table.warehouse == wh_table.name)
		.select(
			Case()
			.when(
				Count(bin_table.name) > 0, IfNull(Sum(bin_table.stock_value) / Sum(bin_table.actual_qty), 0.0)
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

	item_valuation = item_valuation.run(as_dict=True)[0]

	valuation_rate = item_valuation.get("valuation_rate")

	# None: no Bin, e.g. a source warehouse that never held the item
	if flt(valuation_rate) <= 0:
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

		valuation_rate = flt(last_val_rate[0].get("valuation_rate")) if last_val_rate else 0

	if not valuation_rate:
		valuation_rate = frappe.db.get_value("Item", item_code, "valuation_rate")

	return flt(valuation_rate)


def get_list_context(context):
	context.title = _("Bill of Materials")
	# context.introduction = _('Boms')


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

	group_by_cond = "group by item_code, stock_uom, operation"
	if frappe.get_cached_value("BOM", bom, "track_semi_finished_goods"):
		fetch_exploded = 0
		group_by_cond = "group by item_code, operation_row_id, stock_uom"

	if fetch_secondary_items:
		fetch_exploded = 0
		group_by_cond = "group by item_code, secondary_item_type"

	# Did not use qty_consumed_per_unit in the query, as it leads to rounding loss
	query = """select
				bom_item.item_code,
				bom_item.idx,
				item.item_name,
				sum(bom_item.{qty_field}/ifnull(bom.quantity, 1)) * %(qty)s as qty,
				sum(bom_item.stock_qty/ifnull(bom.quantity, 1)) * %(qty)s as stock_qty,
				item.image,
				bom.project,
				item.stock_uom,
				item.item_group,
				item.allow_alternative_item,
				item_default.default_warehouse,
				item_default.expense_account as expense_account,
				item_default.buying_cost_center as cost_center
				{select_columns}
			from
				`tab{table}` bom_item
				JOIN `tabBOM` bom ON bom_item.parent = bom.name
				JOIN `tabItem` item ON item.name = bom_item.item_code
				LEFT JOIN `tabItem Default` item_default
					ON item_default.parent = item.name and item_default.company = %(company)s
			where
				bom_item.docstatus < 2
				and bom.name = %(bom)s
				and (item.is_stock_item in (1, {is_stock_item})
				{where_conditions}
				{group_by_cond}
				order by idx"""

	is_stock_item = cint(not include_non_stock_items)
	if cint(fetch_exploded):
		query = query.format(
			table="BOM Explosion Item",
			where_conditions=")",
			is_stock_item=is_stock_item,
			qty_field="stock_qty",
			group_by_cond=group_by_cond,
			select_columns=""", bom_item.source_warehouse, bom_item.operation,
				bom_item.include_item_in_manufacturing, bom_item.description, bom_item.rate, bom_item.sourced_by_supplier,
				sum(bom_item.stock_qty/ifnull(bom.quantity, 1)) * bom_item.rate * %(qty)s as amount,
				(Select idx from `tabBOM Item` where item_code = bom_item.item_code and parent = %(parent)s limit 1) as idx""",
		)

		items = frappe.db.sql(
			query, {"parent": bom, "qty": qty, "bom": bom, "company": company}, as_dict=True
		)
	elif fetch_secondary_items:
		query = query.format(  # nosemgrep
			table="BOM Secondary Item",
			where_conditions=")",
			select_columns=", item.description, bom_item.cost_allocation_per, sum(bom_item.process_loss_qty/ifnull(bom.quantity, 1)) * %(qty)s as process_loss_qty, bom_item.secondary_item_type, bom_item.name, bom_item.valuation_type, bom_item.base_cost / nullif(bom_item.stock_qty, 0) as manual_rate",
			is_stock_item=is_stock_item,
			qty_field="stock_qty",
			group_by_cond=group_by_cond,
		)

		items = frappe.db.sql(query, {"qty": qty, "bom": bom, "company": company}, as_dict=True)
	else:
		rate_col = "bom_item.base_rate"
		if fetch_qty_in_stock_uom:
			rate_col += " / ifnull(nullif(bom_item.conversion_factor, 0), 1)"

		query = query.format(
			table="BOM Item",
			where_conditions="or bom_item.is_phantom_item)",
			is_stock_item=is_stock_item,
			qty_field="stock_qty" if fetch_qty_in_stock_uom else "qty",
			select_columns=f""", bom_item.rate, bom_item.uom, bom_item.conversion_factor, bom_item.source_warehouse,
				bom_item.operation, bom_item.include_item_in_manufacturing, bom_item.sourced_by_supplier,
				sum(bom_item.stock_qty/ifnull(bom.quantity, 1)) * bom_item.rate * %(qty)s as amount,
				bom_item.description, {rate_col} as rate, bom_item.operation_row_id, bom_item.is_phantom_item , bom_item.bom_no """,
			group_by_cond=group_by_cond,
		)
		items = frappe.db.sql(query, {"qty": qty, "bom": bom, "company": company}, as_dict=True)

	for item in items:
		key = item.item_code
		if fetch_secondary_items:
			key = (item.item_code, item.secondary_item_type or "")

		if item.operation_row_id:
			key = (item.item_code, item.operation_row_id)

		if item.operation:
			key = (item.item_code, item.operation)

		stock_qty = item.pop("stock_qty")
		if item.get("is_phantom_item"):
			data = get_bom_items_as_dict(
				item.get("bom_no"),
				company,
				qty=stock_qty,
				fetch_exploded=fetch_exploded,
				fetch_secondary_items=fetch_secondary_items,
				include_non_stock_items=include_non_stock_items,
				fetch_qty_in_stock_uom=fetch_qty_in_stock_uom,
				ignore_permissions=ignore_permissions,
			)

			for k, v in data.items():
				if item_dict.get(k):
					item_dict[k]["qty"] += flt(v.qty)
				else:
					item_dict[k] = v

		elif key in item_dict:
			item_dict[key]["qty"] += flt(item.qty)
		else:
			item_dict[key] = item

	fields = [
		["Account", "expense_account", "stock_adjustment_account"],
		["Cost Center", "cost_center", "cost_center"],
		["Warehouse", "default_warehouse", ""],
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
				item_dict[item][d[1]] = frappe.get_cached_value("Company", company, d[2]) if d[2] else None

	return item_dict


@frappe.whitelist()
def get_bom_items(bom, company, qty=1, fetch_exploded=1):
	frappe.has_permission("BOM", "read", doc=bom, throw=True)

	items = get_bom_items_as_dict(
		bom, company, qty, fetch_exploded, include_non_stock_items=True, ignore_permissions=False
	).values()
	items = list(items)
	items.sort(key=functools.cmp_to_key(lambda a, b: a.item_code > b.item_code and 1 or -1))
	return items


def validate_bom_no(item, bom_no):
	"""Validate BOM No of sub-contracted items"""
	bom = get_usable_bom(bom_no)
	if item:
		rm_item_exists = False
		for d in bom.items:
			if d.item_code.lower() == item.lower():
				rm_item_exists = True
		for d in bom.secondary_items:
			if d.item_code.lower() == item.lower():
				rm_item_exists = True
		if _bom_produces_item(bom, item):
			rm_item_exists = True
		if not rm_item_exists:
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


def _bom_produces_item(bom, item):
	return (
		bom.item.lower() == item.lower()
		or bom.item.lower() == cstr(frappe.db.get_value("Item", item, "variant_of")).lower()
	)


@frappe.whitelist()
def get_children(doctype=None, parent=None, is_root=False, **filters):
	if not parent or parent == "BOM":
		frappe.msgprint(_("Please select a BOM"))
		return

	if parent:
		frappe.form_dict.parent = parent

	if frappe.form_dict.parent:
		bom_doc = frappe.get_cached_doc("BOM", frappe.form_dict.parent)
		frappe.has_permission("BOM", doc=bom_doc, throw=True)

		bom_items = frappe.get_all(
			"BOM Item",
			fields=["item_code", "bom_no as value", "stock_qty", "qty", "uom", "is_phantom_item", "bom_no"],
			filters=[["parent", "=", frappe.form_dict.parent]],
			order_by="idx",
		)

		item_names = tuple(d.get("item_code") for d in bom_items)

		items = frappe.get_list(
			"Item",
			fields=["image", "description", "name", "stock_uom", "item_name", "is_sub_contracted_item"],
			filters=[["name", "in", item_names]],
		)  # to get only required item dicts

		for bom_item in bom_items:
			# extend bom_item dict with respective item dict
			bom_item.update(
				# returns an item dict from items list which matches with item_code
				next(item for item in items if item.get("name") == bom_item.get("item_code"))
			)

			bom_item.parent_bom_qty = bom_doc.quantity
			bom_item.expandable = 0 if bom_item.value in ("", None) else 1

		return bom_items


def add_additional_cost(stock_entry, work_order, job_card=None):
	# Add non stock items cost in the additional cost
	stock_entry.additional_costs = []
	expense_account = frappe.get_value(
		"Company",
		work_order.company,
		"default_operating_cost_account",
	)
	add_non_stock_items_cost(stock_entry, work_order, expense_account, job_card=job_card)
	add_operations_cost(stock_entry, work_order, expense_account, job_card=job_card)


def add_non_stock_items_cost(stock_entry, work_order, expense_account, job_card=None):
	bom = frappe.get_doc("BOM", work_order.bom_no)

	table = "items"
	if work_order and not job_card:
		table = "exploded_items" if work_order.get("use_multi_level_bom") else "items"

	rows = bom.get(table)
	if job_card:
		rows = [row for row in rows if _is_job_card_row(row, job_card, work_order)]

	items = frappe._dict()
	for d in rows:
		# Phantom item is exploded, so its cost is considered via its components
		if d.get("is_phantom_item"):
			continue

		items.setdefault(d.item_code, 0)
		items[d.item_code] += flt(d.base_amount if table == "items" else d.amount)

	non_stock_items = frappe.get_all(
		"Item",
		fields="name",
		filters=[
			["name", "in", list(items.keys())],
			[IfNull(Field("is_stock_item"), 0), "=", 0],
		],
		as_list=1,
	)

	non_stock_items_cost = 0.0
	for name in non_stock_items:
		non_stock_items_cost += (
			flt(items.get(name[0])) * flt(stock_entry.fg_completed_qty) / flt(bom.quantity)
		)

	if non_stock_items_cost:
		stock_entry.append(
			"additional_costs",
			{
				"expense_account": expense_account,
				"description": _("Non stock items"),
				"amount": non_stock_items_cost,
			},
		)


def _is_job_card_row(row, job_card, work_order):
	"""Whether the row is charged on this card's output; rows of no operation go to the last one."""
	if row.operation_row_id or row.operation:
		return job_card.is_own_material(row) or _is_carried_row(row, work_order, job_card)
	return job_card.finished_good == work_order.production_item


def _is_carried_row(row, work_order, job_card):
	operations = get_carried_operations(work_order, job_card)
	if row.operation_row_id:
		return cint(row.operation_row_id) in {cint(operation.idx) for operation in operations}
	return row.operation in {operation.operation for operation in operations}


def get_carried_operations(work_order, job_card):
	if not (work_order.skip_semi_finished_goods and job_card.finished_good == work_order.production_item):
		return []

	return [row for row in work_order.operations if not row.finished_good]


def get_costed_operations(work_order, job_card):
	return [
		row for row in work_order.operations if row.name == job_card.operation_id
	] + get_carried_operations(work_order, job_card)


def _split_by_component_rate(amount, workstation_cost, total_component_rate):
	"""Amount per component by rate, rounded on the running total so the shares add up to it."""
	precision = frappe.get_precision("Landed Cost Taxes and Charges", "amount")
	amounts, allocated, cumulative_rate = [], 0.0, 0.0
	for wc in workstation_cost:
		cumulative_rate += flt(wc.operating_cost)
		cumulative_amount = flt(amount * cumulative_rate / total_component_rate, precision)
		amounts.append(flt(cumulative_amount - allocated, precision))
		allocated = cumulative_amount
	return amounts


def add_operating_cost_component_wise(stock_entry, work_order=None, op_expense_account=None, job_card=None):
	if not work_order:
		return False

	cost_added = False
	without_components = []
	for row in get_costed_operations(work_order, job_card) if job_card else work_order.operations:
		if not row.actual_operation_time:
			continue

		workstation_cost = _get_operating_components(row)
		total_component_rate = sum(flt(wc.operating_cost) for wc in workstation_cost)
		if not total_component_rate:
			without_components.append(row)

		if not (flt(row.actual_operating_cost) and total_component_rate):
			continue

		amount, qty = _get_operation_cost_and_qty(stock_entry, work_order, row)
		if amount <= 0:
			continue

		# A row per component, even a zero amount, so each records the qty consumed
		component_amounts = _split_by_component_rate(amount, workstation_cost, total_component_rate)
		for wc, component_amount in zip(workstation_cost, component_amounts, strict=True):
			expense_account = (
				get_component_account(wc.operating_component, stock_entry.company) or op_expense_account
			)
			stock_entry.append(
				"additional_costs",
				{
					"expense_account": expense_account,
					"description": _("{0} Operating Cost for operation {1}").format(
						wc.operating_component, row.operation
					),
					"amount": component_amount,
					"has_operating_cost": 1,
					"operation_id": row.name,
					"operating_component": wc.operating_component,
					"qty": qty,
				},
			)

		cost_added = True

	if cost_added:
		for row in without_components:
			_add_operation_cost(stock_entry, work_order, row, op_expense_account)

	return cost_added


def _get_operating_components(row):
	# an operation planned on a Workstation Type has no workstation
	parent, parenttype = (
		(row.workstation, "Workstation") if row.workstation else (row.workstation_type, "Workstation Type")
	)
	return frappe.get_all(
		"Workstation Cost",
		fields=["operating_component", "operating_cost"],
		filters={"parent": parent, "parenttype": parenttype, "operating_cost": (">", 0)},
		order_by="idx",
	)


def _add_operation_cost(stock_entry, work_order, operation, expense_account):
	amount, qty = _get_operation_cost_and_qty(stock_entry, work_order, operation)
	if amount > 0:
		_append_operating_cost(stock_entry, expense_account, amount, operation_id=operation.name, qty=qty)


def _get_operation_cost_and_qty(stock_entry, work_order, operation):
	from erpnext.stock.doctype.stock_entry.stock_entry import get_consumed_operating_cost

	qty = flt(stock_entry.fg_completed_qty)
	if not flt(operation.completed_qty):
		cost_per_unit = flt(operation.planned_operating_cost) / flt(work_order.qty) if work_order.qty else 0
		return cost_per_unit * qty, qty

	consumed = get_consumed_operating_cost(work_order.name, stock_entry.bom_no, operation.name)
	remaining_cost = flt(operation.actual_operating_cost) - sum(flt(row.consumed_cost) for row in consumed)
	remaining_qty = flt(operation.completed_qty) - max((flt(row.consumed_qty) for row in consumed), default=0)
	if remaining_qty <= 0:
		return 0, 0

	# a job card entry's loss is its operation's own, which completed qty leaves out
	if stock_entry.job_card:
		qty = flt(qty - flt(stock_entry.process_loss_qty), stock_entry.precision("fg_completed_qty"))

	qty = min(remaining_qty, qty)
	return remaining_cost / remaining_qty * qty, qty


def _append_operating_cost(stock_entry, expense_account, amount, **operation_fields):
	stock_entry.append(
		"additional_costs",
		{
			"expense_account": expense_account,
			"description": _("Operating Cost as per Work Order / BOM"),
			"amount": flt(amount, frappe.get_precision("Landed Cost Taxes and Charges", "amount")),
			"has_operating_cost": 1,
			**operation_fields,
		},
	)


def _add_fg_based_operating_cost(stock_entry, work_order, expense_account, job_card=None):
	"""FG-based costs of the multi-level BOM tree, next to the costs of its operations."""
	if job_card or not work_order.use_multi_level_bom:
		return

	unit_cost = get_op_cost_from_sub_assemblies(work_order.bom_no, skip_boms_with_operations=True)
	if unit_cost:
		_append_operating_cost(stock_entry, expense_account, unit_cost * flt(stock_entry.fg_completed_qty))


@frappe.request_cache
def get_component_account(parent, company):
	return frappe.db.get_value(
		"Workstation Operating Component Account", {"parent": parent, "company": company}, "expense_account"
	)


def makes_semi_finished_good(work_order, job_card=None) -> bool:
	"""Work order level costs go to the finished good, not to a semi-finished good of a job card."""
	return bool(job_card and job_card.finished_good and job_card.finished_good != work_order.production_item)


def _add_additional_operating_cost(stock_entry, work_order, expense_account, job_card=None):
	if not (work_order and work_order.additional_operating_cost and work_order.qty):
		return

	if makes_semi_finished_good(work_order, job_card):
		return

	per_unit = flt(work_order.additional_operating_cost) / flt(work_order.qty)
	if not per_unit:
		return

	stock_entry.append(
		"additional_costs",
		{
			"expense_account": expense_account,
			"description": "Additional Operating Cost",
			"amount": per_unit * flt(stock_entry.fg_completed_qty),
		},
	)


def add_operations_cost(stock_entry, work_order=None, expense_account=None, job_card=None):
	from erpnext.stock.doctype.stock_entry.stock_entry import (
		get_remaining_operating_cost,
		uses_sub_assembly_operating_cost,
	)

	remaining_operating_cost = get_remaining_operating_cost(work_order, stock_entry.bom_no)

	if remaining_operating_cost:
		cost_added = add_operating_cost_component_wise(
			stock_entry,
			work_order,
			expense_account,
			job_card=job_card,
		)

		if cost_added:
			_add_fg_based_operating_cost(stock_entry, work_order, expense_account, job_card)
		elif not job_card:
			if work_order.operations and not uses_sub_assembly_operating_cost(work_order, stock_entry.bom_no):
				for operation in work_order.operations:
					_add_operation_cost(stock_entry, work_order, operation, expense_account)
				_add_fg_based_operating_cost(stock_entry, work_order, expense_account)
			else:
				_append_operating_cost(
					stock_entry, expense_account, remaining_operating_cost * flt(stock_entry.fg_completed_qty)
				)
		else:
			for operation in get_costed_operations(work_order, job_card):
				_add_operation_cost(stock_entry, work_order, operation, expense_account)

	_add_additional_operating_cost(stock_entry, work_order, expense_account, job_card)

	def get_max_operation_quantity():
		table = frappe.qb.DocType("Job Card")
		query = (
			frappe.qb.from_(table)
			.select(Sum(table.total_completed_qty).as_("qty"))
			.where(
				(table.docstatus == 1)
				& (table.work_order == work_order.name)
				& (table.is_corrective_job_card == 0)
			)
			.groupby(table.operation)
		)
		if work_order.track_semi_finished_goods:
			# semi-finished good quantities are not finished good units
			query = query.where(table.finished_good == work_order.production_item)

		return min([d.qty for d in query.run(as_dict=True)], default=0)

	if (
		work_order
		and work_order.corrective_operation_cost
		and not makes_semi_finished_good(work_order, job_card)
		and _corrective_cost_enabled()
	):
		max_qty = get_max_operation_quantity() - work_order.produced_qty
		remaining_corrective_cost = work_order.corrective_operation_cost - _utilised_corrective_cost(
			work_order
		)
		stock_entry.append(
			"additional_costs",
			{
				"expense_account": expense_account,
				"description": "Corrective Operation Cost",
				"has_corrective_cost": 1,
				"amount": remaining_corrective_cost / max_qty * flt(stock_entry.fg_completed_qty),
			},
		)


def _corrective_cost_enabled():
	return cint(
		frappe.db.get_single_value(
			"Manufacturing Settings", "add_corrective_operation_cost_in_finished_good_valuation"
		)
	)


def _utilised_corrective_cost(work_order):
	"""Corrective operation cost booked by Manufacture entries and Subcontracting Receipts, net of returns."""
	charges = frappe.qb.DocType("Landed Cost Taxes and Charges")
	on_entries = charges.parent.isin(_manufacture_stock_entries(work_order))
	on_receipts = (
		(charges.work_order == work_order.name)
		& (charges.parenttype == "Subcontracting Receipt")
		& (charges.docstatus == 1)
	)
	query = (
		frappe.qb.from_(charges)
		.select(Sum(charges.amount))
		.where((charges.has_corrective_cost == 1) & (on_entries | on_receipts))
	)
	return flt(query.run()[0][0])


def _manufacture_stock_entries(work_order):
	stock_entry = frappe.qb.DocType("Stock Entry")
	return (
		frappe.qb.from_(stock_entry)
		.select(stock_entry.name)
		.where(
			(stock_entry.docstatus == 1)
			& (stock_entry.work_order == work_order.name)
			& (stock_entry.purpose == "Manufacture")
		)
	)


def get_subcontracted_work_order_costs(work_order, qty_by_item_row):
	"""Additional cost rows of a Work Order for the finished goods of its subcontracted final operation."""
	row = {
		"expense_account": frappe.get_cached_value(
			"Company", work_order.company, "default_operating_cost_account"
		),
		"work_order": work_order.name,
	}
	additional_per_unit = flt(work_order.additional_operating_cost) / flt(work_order.qty)
	corrective_per_unit = _subcontracted_corrective_cost_per_unit(work_order, sum(qty_by_item_row.values()))
	qtys = list(qty_by_item_row.values())
	precision = frappe.get_precision(
		"Landed Cost Taxes and Charges", "amount", currency=erpnext.get_company_currency(work_order.company)
	)
	amounts = zip(
		qty_by_item_row,
		_split_per_unit_cost(additional_per_unit, qtys, precision),
		_split_per_unit_cost(corrective_per_unit, qtys, precision),
		strict=True,
	)

	costs = []
	for item_row, additional_amount, corrective_amount in amounts:
		if additional_per_unit:
			costs.append(
				{
					**row,
					"item_row": item_row,
					"description": "Additional Operating Cost",
					"amount": additional_amount,
				}
			)
		if corrective_per_unit:
			costs.append(
				{
					**row,
					"item_row": item_row,
					"description": "Corrective Operation Cost",
					"has_corrective_cost": 1,
					"amount": corrective_amount,
				}
			)
	return costs


def _split_per_unit_cost(per_unit_cost, qtys, precision):
	"""Cost of each qty, rounded on the running total so the shares add up to the cost of all qtys."""
	amounts, allocated, cumulative_qty = [], 0.0, 0.0
	for qty in qtys:
		cumulative_qty += qty
		cumulative_amount = flt(per_unit_cost * cumulative_qty, precision)
		amounts.append(flt(cumulative_amount - allocated, precision))
		allocated = cumulative_amount
	return amounts


def _subcontracted_corrective_cost_per_unit(work_order, receipt_qty):
	"""Corrective operation cost left, over the qty left to produce, but at least over this receipt's qty."""
	if not (work_order.corrective_operation_cost and _corrective_cost_enabled()):
		return 0

	# a subcontracted job card records no completed qty, so the Work Order qty is the limit
	remaining_qty = max(flt(work_order.qty) - _subcontracted_qty_received(work_order), receipt_qty)
	remaining_cost = flt(work_order.corrective_operation_cost) - _utilised_corrective_cost(work_order)
	return remaining_cost / remaining_qty


def _subcontracted_qty_received(work_order):
	"""Finished good qty received for the subcontracted final operation, process loss included."""
	job_card = frappe.qb.DocType("Job Card")
	item = frappe.qb.DocType("Subcontracting Receipt Item")
	returned = item.as_("returned")
	query = (
		frappe.qb.from_(item)
		.inner_join(job_card)
		.on(job_card.name == item.job_card)
		.left_join(returned)
		.on(returned.name == item.subcontracting_receipt_item)
		.select(Sum(item.qty + item.process_loss_qty))
		.where(
			(item.docstatus == 1)
			# a return from the rejected warehouse takes back no Work Order costs
			& (returned.rejected_warehouse.isnull() | (item.warehouse != returned.rejected_warehouse))
			& (job_card.work_order == work_order.name)
			& (job_card.is_subcontracted == 1)
			& (job_card.is_corrective_job_card == 0)
			& (job_card.finished_good == work_order.production_item)
		)
	)
	return flt(query.run()[0][0])


@frappe.whitelist()
def get_bom_diff(bom1: str, bom2: str):
	if bom1 == bom2:
		frappe.throw(
			_("BOM 1 {0} and BOM 2 {1} should not be same").format(frappe.bold(bom1), frappe.bold(bom2))
		)

	doc1 = frappe.get_doc("BOM", bom1)
	doc2 = frappe.get_doc("BOM", bom2)

	doc1.check_permission()
	doc2.check_permission()

	out = get_diff(doc1, doc2)
	out.row_changed = []
	out.added = []
	out.removed = []

	for df in doc1.meta.fields:
		diff_table_field(df, doc1, doc2, out)

	return out


def diff_table_field(df, doc1, doc2, out):
	from frappe.model import table_fields

	if df.fieldtype not in table_fields:
		return

	identifiers = {
		"operations": "operation",
		"items": "item_code",
		"secondary_items": "item_code",
		"exploded_items": "item_code",
	}
	identifier = identifiers.get(df.fieldname)
	if not identifier:
		return
	old_rows = {}
	for row in doc1.get(df.fieldname):
		old_rows.setdefault(row.get(identifier), []).append(row)

	unmatched_rows = []
	for index, row in enumerate(doc2.get(df.fieldname)):
		if not pop_unchanged_row(old_rows.get(row.get(identifier), []), row):
			unmatched_rows.append((index, row))

	collect_row_changes(df, identifier, old_rows, unmatched_rows, out)
	for rows in old_rows.values():
		out.removed.extend([df.fieldname, row.as_dict()] for row in rows)


def pop_unchanged_row(candidates, row):
	for index, candidate in enumerate(candidates):
		if not get_diff(candidate, row, for_child=True):
			return candidates.pop(index)


def collect_row_changes(df, identifier, old_rows, unmatched_rows, out):
	for index, row in unmatched_rows:
		candidates = old_rows.get(row.get(identifier))
		if not candidates:
			out.added.append([df.fieldname, row.as_dict()])
			continue

		diff = get_diff(candidates.pop(0), row, for_child=True)
		if diff and diff.changed:
			out.row_changed.append((df.fieldname, index, row.get(identifier), diff.changed))


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def item_query(doctype, txt, searchfield, start, page_len, filters):
	meta = frappe.get_meta("Item", cached=True)
	searchfields = meta.get_search_fields()

	order_by = "idx desc, name, item_name"

	fields = ["name", "item_name", "item_group", "description"]
	fields.extend([field for field in searchfields if field not in ["name", "item_group", "description"]])

	if not searchfields:
		searchfields = ["name"]

	query_filters = [
		["disabled", "=", 0],
		[IfNull(Field("end_of_life"), "3099-12-31"), ">", today()],
	]

	or_cond_filters = []
	if txt:
		for s_field in searchfields:
			or_cond_filters.append([s_field, "like", f"%{txt}%"])

		barcodes = frappe.get_all(
			"Item Barcode",
			fields=["parent as item_code"],
			filters={"barcode": ("like", f"%{txt}%")},
			distinct=True,
		)

		barcodes = [d.item_code for d in barcodes]
		if barcodes:
			or_cond_filters.append(["name", "in", barcodes])

	if filters and filters.get("item_code"):
		has_variants = frappe.get_cached_value("Item", filters.get("item_code"), "has_variants")
		if not has_variants:
			query_filters.append(["has_variants", "=", 0])

	if filters:
		for fieldname, value in filters.items():
			# link_filters arrive as [operator, value]
			query_filters.append(
				[fieldname, *value] if isinstance(value, list | tuple) else [fieldname, "=", value]
			)

	return frappe.get_list(
		"Item",
		fields=fields,
		filters=query_filters,
		or_filters=or_cond_filters,
		order_by=order_by,
		limit_start=start,
		limit_page_length=page_len,
		as_list=1,
	)


@frappe.whitelist()
def make_variant_bom(
	source_name: str,
	bom_no: str,
	item: str,
	variant_items: str | list,
	target_doc: str | dict | Document | None = None,
):
	from erpnext.manufacturing.doctype.work_order.work_order import add_variant_item

	def postprocess(source, doc):
		doc.item = item

		item_data = _get_item_details(item)
		doc.update(
			{
				"item_name": item_data.item_name,
				"description": item_data.description,
				"uom": item_data.stock_uom,
				"allow_alternative_item": item_data.allow_alternative_item,
			}
		)

		mapped_rows = len(doc.items)
		add_variant_item(variant_items, doc, source_name)
		for row in doc.items[mapped_rows:]:
			row.qty = flt(row.qty) * (flt(source.quantity) or 1)
			row.stock_qty = flt(row.qty * row.conversion_factor, row.precision("stock_qty"))

	doc = get_mapped_doc(
		"BOM",
		source_name,
		{
			"BOM": {"doctype": "BOM", "validation": {"docstatus": ["=", 1]}},
			"BOM Item": {
				"doctype": "BOM Item",
				# stop get_mapped_doc copying parent bom_no to children
				"field_no_map": ["bom_no"],
				"condition": lambda doc: doc.has_variants == 0,
			},
		},
		target_doc,
		postprocess,
	)

	return doc


def get_op_cost_from_sub_assemblies(bom_no, op_cost=0, skip_boms_with_operations=False):
	"""Per unit operating cost of the BOM tree. Skipped BOMs are costed by Work Order operations."""
	conversion_rate = flt(frappe.get_cached_value("BOM", bom_no, "conversion_rate")) or 1
	unit_cost = _get_unit_operating_cost(bom_no, {}, skip_boms_with_operations)
	return flt(op_cost) + unit_cost * conversion_rate


def _get_unit_operating_cost(bom_no, unit_costs, skip_boms_with_operations=False):
	if bom_no in unit_costs:
		return unit_costs[bom_no]

	bom = frappe.get_cached_value(
		"BOM", bom_no, ["operating_cost", "quantity", "with_operations"], as_dict=True
	)
	quantity = flt(bom.quantity) or 1
	cost = 0 if skip_boms_with_operations and bom.with_operations else flt(bom.operating_cost) / quantity

	for row in frappe.get_all(
		"BOM Item",
		filters={"parent": bom_no, "parenttype": "BOM", "docstatus": 1, "bom_no": ("is", "set")},
		fields=["bom_no", "stock_qty"],
	):
		child_cost = _get_unit_operating_cost(row.bom_no, unit_costs, skip_boms_with_operations)
		cost += flt(row.stock_qty) / quantity * child_cost

	unit_costs[bom_no] = cost
	return cost


def get_secondary_process_loss_qty(row) -> float:
	"""Rounded process loss qty of a secondary row, capped as rounding can take it above the row's qty."""
	return min(
		flt(flt(row.stock_qty) * flt(row.process_loss_per) / 100, row.precision("process_loss_qty")),
		flt(row.stock_qty),
	)


def get_good_qty(bom):
	good_qty = flt(bom.quantity) - flt(bom.process_loss_qty)
	return good_qty if good_qty > 0 else flt(bom.quantity) or 1


def get_exploded_good_qty(bom):
	"""Qty a child BOM's components are spread over when exploded: a phantom BOM's loss is ignored."""
	return (flt(bom.quantity) or 1) if bom.is_phantom_bom else get_good_qty(bom)


def get_secondary_items_from_sub_assemblies(bom_no, company, qty, secondary_items=None):
	"""Secondary items of the sub-assembly BOMs at every level, for qty of the BOM's item, by BOM row."""
	if secondary_items is None:
		secondary_items = {}

	# by BOM, not item: two BOMs of one sub-assembly have their own yield and secondary items
	qty_per_bom = defaultdict(float)
	bom_qty = flt(frappe.get_cached_value("BOM", bom_no, "quantity")) or 1
	for row in frappe.get_all(
		"BOM Item",
		filters={"parent": bom_no, "docstatus": 1},
		fields=["bom_no", "stock_qty"],
		order_by="idx asc",
	):
		if row.bom_no:
			qty_per_bom[row.bom_no] += flt(row.stock_qty) * flt(qty) / bom_qty

	for sub_bom_no, sub_assembly_qty in qty_per_bom.items():
		# the sub-assembly's process loss makes more of it than the parent consumes, as in the explosion
		bom = frappe.get_cached_value(
			"BOM", sub_bom_no, ["quantity", "process_loss_qty", "is_phantom_bom"], as_dict=True
		)
		qty_made = sub_assembly_qty * flt(bom.quantity) / get_exploded_good_qty(bom)
		items = get_bom_items_as_dict(
			sub_bom_no, company, qty=qty_made, fetch_exploded=0, fetch_secondary_items=1
		)
		for item in items.values():
			# a BOM reached through two paths makes its rows for both
			if item.name in secondary_items:
				secondary_items[item.name].qty += flt(item.qty)
				secondary_items[item.name].process_loss_qty += flt(item.process_loss_qty)
			else:
				secondary_items[item.name] = item

		get_secondary_items_from_sub_assemblies(sub_bom_no, company, qty_made, secondary_items)

	return secondary_items


def get_backflush_based_on(*bom_nos):
	for bom_no in filter(None, bom_nos):
		if backflush_based_on := frappe.get_cached_value("BOM", bom_no, "backflush_based_on"):
			return backflush_based_on

	return frappe.db.get_single_value("Manufacturing Settings", "backflush_raw_materials_based_on")
