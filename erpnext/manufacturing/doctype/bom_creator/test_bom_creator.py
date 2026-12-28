# Copyright (c) 2023, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe

from erpnext.manufacturing.doctype.bom.test_bom import operations_and_job_cards_disabled
from erpnext.manufacturing.doctype.bom_creator.bom_csv_file import read_bom_csv_file
from erpnext.manufacturing.doctype.bom_creator.item_matcher import ItemMatcher
from erpnext.manufacturing.doctype.bom_creator.step_file import read_step_file
from erpnext.manufacturing.doctype.work_order.work_order import get_process_manufacturing_boms
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.tests.utils import ERPNextTestSuite

BICYCLE_PRODUCTS = {
	"BIKE-100": "Bicycle",
	"FRAME-ASM": "Frame Assembly",
	"TUBE-25": "Frame Tube \\X2\\00D8\\X0\\25",
	"BOLT-M6": "Bolt M6",
	"WHEEL-26": "Wheel",
}
BICYCLE_LINKS = [
	("BIKE-100", "FRAME-ASM", 1),
	("FRAME-ASM", "TUBE-25", 3),
	("FRAME-ASM", "BOLT-M6", 4),
	("BIKE-100", "WHEEL-26", 2),
	("BIKE-100", "BOLT-M6", 2),
]


class TestBOMCreator(ERPNextTestSuite):
	def test_changed_part_item_resets_uom_and_bom(self):
		design = make_mapped_design()
		part = [row for row in design.items if row.item_code][-1]
		boxed_item = make_boxed_item(12)
		bom_no = make_test_bom(boxed_item, 1, {part.item_code: 1})
		part.update({"item_code": boxed_item, "uom": "Box", "bom_no": bom_no, "do_not_explode": 0})
		design.save()

		part.item_code = make_boxed_item(6)
		design.save()
		self.assertEqual((part.uom, part.conversion_factor, part.bom_no), ("Box", 6, None))

		part.item_code = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		design.save()
		self.assertEqual((part.uom, part.conversion_factor, part.stock_qty), ("Kg", 1, part.qty))

	def test_step_file_gives_assembly_tree_with_quantities(self):
		design = read_step_file(make_step_content(BICYCLE_PRODUCTS, BICYCLE_LINKS))

		self.assertEqual(design["design_name"], "Bicycle")
		frame, wheel, bolt = design["parts"]
		self.assertEqual((frame["part_number"], frame["quantity"]), ("FRAME-ASM", 1))
		self.assertEqual((wheel["part_number"], wheel["quantity"]), ("WHEEL-26", 2))
		self.assertEqual((bolt["part_number"], bolt["quantity"]), ("BOLT-M6", 2))
		self.assertEqual(
			[(part["part_name"], part["quantity"]) for part in frame["children"]],
			[("Frame Tube Ø25", 3), ("Bolt M6", 4)],
		)

	def test_incomplete_step_file_is_rejected_with_a_message(self):
		content = make_step_content(BICYCLE_PRODUCTS, BICYCLE_LINKS)
		cut = content.index("NEXT_ASSEMBLY_USAGE_OCCURRENCE") + len("NEXT_ASSEMBLY_USAGE_OCCURRENCE('NAUO")

		self.assertRaisesRegex(frappe.ValidationError, "incomplete or damaged", read_step_file, content[:cut])

	def test_step_file_with_a_damaged_reference_is_rejected_with_a_message(self):
		content = make_step_content(BICYCLE_PRODUCTS, BICYCLE_LINKS).replace(
			"'NAUO1001','','',#", "'NAUO1001','','',#X"
		)

		self.assertRaisesRegex(frappe.ValidationError, "incomplete or damaged", read_step_file, content)

	def test_step_file_with_more_parts_than_the_limit_is_rejected(self):
		with patch("erpnext.manufacturing.doctype.bom_creator.step_file.MAX_PARTS", 6):
			self.assertEqual(
				len(read_step_file(make_step_content(BICYCLE_PRODUCTS, BICYCLE_LINKS))["parts"]), 3
			)

		with patch("erpnext.manufacturing.doctype.bom_creator.step_file.MAX_PARTS", 5):
			self.assertRaisesRegex(
				frappe.ValidationError,
				"more than 5 parts",
				read_step_file,
				make_step_content(BICYCLE_PRODUCTS, BICYCLE_LINKS),
			)

	def test_step_file_with_shared_subassemblies_stops_at_the_part_limit(self):
		products = {"ASSEMBLY-0": "Assembly"}
		links = []
		parents = ["ASSEMBLY-0"]
		for level in range(1, 14):
			children = [f"PART-{level}-A", f"PART-{level}-B"]
			products.update({child: child for child in children})
			links += [(parent, child, 1) for parent in parents for child in children]
			parents = children

		self.assertRaisesRegex(
			frappe.ValidationError, "more than 5000 parts", read_step_file, make_step_content(products, links)
		)

	def test_design_file_must_be_readable_by_the_user(self):
		from frappe.core.doctype.file.file import File

		from erpnext.manufacturing.doctype.bom_creator.bom_creator import read_design_file

		file_url = make_step_file(BICYCLE_PRODUCTS, BICYCLE_LINKS)
		self.assertEqual(read_design_file(file_url)["design_name"], "Bicycle")

		with patch.object(File, "is_downloadable", return_value=False):
			self.assertRaises(frappe.PermissionError, read_design_file, file_url)

	def test_design_file_must_be_a_step_or_csv_file(self):
		from erpnext.manufacturing.doctype.bom_creator.bom_creator import read_design_file

		file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"{frappe.generate_hash(length=8)}.txt",
				"content": "Level,Part Number,Quantity\n1,FRAME-ASM,1\n",
				"is_private": 1,
			}
		).insert()
		self.assertRaisesRegex(frappe.ValidationError, "STEP file", read_design_file, file.file_url)

	def test_csv_file_with_levels_or_item_numbers_gives_same_tree(self):
		by_level = read_bom_csv_file(
			"Level,Part Number,Part Name,Quantity\n1,FRAME-ASM,Frame Assembly,1\n2,TUBE-25,Frame Tube,3\n1,WHEEL-26,Wheel,2\n"
		)
		by_item_number = read_bom_csv_file(
			"Item Number,Part Number,Part Name,Quantity\n1,FRAME-ASM,Frame Assembly,1\n1.1,TUBE-25,Frame Tube,3\n2,WHEEL-26,Wheel,2\n"
		)

		self.assertEqual(by_level, by_item_number)
		frame, wheel = by_level["parts"]
		self.assertEqual(frame["children"][0]["part_number"], "TUBE-25")
		self.assertEqual(wheel["quantity"], 2)

	def test_csv_file_with_a_blank_level_uses_the_item_number(self):
		design = read_bom_csv_file(
			"Level,Item Number,Part Number,Quantity\n1,1,FRAME-ASM,1\n,1.1,TUBE-25,3\n,2,WHEEL-26,2\n"
		)

		frame, wheel = design["parts"]
		self.assertEqual(frame["children"][0]["part_number"], "TUBE-25")
		self.assertEqual(wheel["part_number"], "WHEEL-26")

	def test_csv_file_needs_a_quantity_column(self):
		self.assertRaisesRegex(
			frappe.ValidationError, "Quantity column", read_bom_csv_file, "Level,Part Number\n1,FRAME-ASM\n"
		)

		design = read_bom_csv_file("Level,Part Number,Qty\n1,FRAME-ASM,4\n")
		self.assertEqual(design["parts"][0]["quantity"], 4)

	def test_csv_file_with_level_gap_is_rejected(self):
		self.assertRaises(
			frappe.ValidationError,
			read_bom_csv_file,
			"Level,Part Number,Quantity\n1,FRAME-ASM,1\n3,TUBE-25,3\n",
		)

	def test_importing_step_file_creates_parts_linked_to_their_assembly(self):
		design = make_design()

		self.assertEqual(design.design_name, "Bicycle")
		parts = {row.part_number: row for row in design.items if row.parent_node_id == 0}
		self.assertEqual(list(parts), ["FRAME-ASM", "WHEEL-26", "BOLT-M6"])
		self.assertTrue(parts["FRAME-ASM"].is_expandable)
		self.assertFalse(parts["WHEEL-26"].is_expandable)

		frame_parts = [row for row in design.items if row.parent_node_id == parts["FRAME-ASM"].node_id]
		self.assertEqual(
			[(row.part_number, row.qty) for row in frame_parts], [("TUBE-25", 3), ("BOLT-M6", 4)]
		)
		self.assertTrue(all(row.source == "CAD File" and row.do_not_explode for row in design.items))

	def test_design_without_file_is_built_by_hand(self):
		for item_code in (
			"_Test Creator Hand Product",
			"_Test Creator Hand Assembly",
			"_Test Creator Hand Part",
		):
			make_item(item_code, {"is_stock_item": 1})

		design = make_bom_creator(
			item_code="_Test Creator Hand Product",
			items=[
				{"node_id": 1, "item_code": "_Test Creator Hand Assembly", "qty": 2},
				{"node_id": 2, "parent_node_id": 1, "item_code": "_Test Creator Hand Part", "qty": 3},
			],
		)
		self.assertEqual(design.design_name, "_Test Creator Hand Product")
		self.assertEqual(design.items[0].part_number, "_Test Creator Hand Assembly")
		design.submit()

		boms = make_boms(design)

		self.assertEqual(get_bom_items(boms["_Test Creator Hand Assembly"]), {"_Test Creator Hand Part": 3})
		self.assertEqual(
			get_bom_items(boms["_Test Creator Hand Product"]), {"_Test Creator Hand Assembly": 2}
		)

	def test_part_tree_makes_a_bom_for_every_assembly(self):
		design = make_mapped_design()
		boms = make_boms(design)

		self.assertEqual(get_bom_items(boms["FRAME-ASM"]), {"TUBE-25": 3, "BOLT-M6": 4})
		finished_good_bom = frappe.get_doc("BOM", boms["BIKE-100"])
		self.assertEqual(
			[(row.item_code, row.qty, row.bom_no) for row in finished_good_bom.items],
			[("FRAME-ASM", 1, boms["FRAME-ASM"]), ("WHEEL-26", 2, ""), ("BOLT-M6", 2, "")],
		)
		self.assertEqual(finished_good_bom.with_operations, 0)
		self.assertEqual(design.status, "Completed")

	def test_boms_get_the_secondary_items_and_process_loss_of_their_level(self):
		make_item("STEEL-OFFCUT", {"is_stock_item": 1, "stock_uom": "Kg"})
		make_item("PACKING-WASTE", {"is_stock_item": 1, "stock_uom": "Kg"})
		design = make_mapped_design()
		frame = get_part(design, "FRAME-ASM")
		frappe.db.set_value("UOM", frame.uom, "must_be_whole_number", 0)
		frame.process_loss_percentage = 5
		design.update({"qty": 10, "process_loss_percentage": 10})
		add_secondary_item(
			design,
			"STEEL-OFFCUT",
			0.5,
			bom=frame.node_id,
			valuation_type="% of Component Cost",
			cost_allocation_per=10,
		)
		add_secondary_item(design, "PACKING-WASTE", 0.25, valuation_type="Manual", cost=4)
		design.save()
		frappe.db.set_value("Item", "WHEEL-26", "valuation_rate", 50)

		boms = make_boms(design)

		frame_bom = frappe.get_doc("BOM", boms["FRAME-ASM"])
		self.assertEqual(frame_bom.process_loss_percentage, 5)
		self.assertEqual(
			[
				(row.item_code, row.qty, row.valuation_type, row.cost_allocation_per)
				for row in frame_bom.secondary_items
			],
			[("STEEL-OFFCUT", 0.5, "% of Component Cost", 10)],
		)
		self.assertEqual(frame_bom.cost_allocation_per, 90)
		bike_bom = frappe.get_doc("BOM", boms["BIKE-100"])
		self.assertEqual((bike_bom.process_loss_percentage, bike_bom.process_loss_qty), (10, 1))
		self.assertEqual(
			[(row.item_code, row.qty, row.uom, row.cost) for row in bike_bom.secondary_items],
			[("PACKING-WASTE", 2.5, "Kg", 40)],
		)

	def test_secondary_items_are_checked_on_save(self):
		make_item("STEEL-OFFCUT", {"is_stock_item": 1})
		design = make_mapped_design()
		frame = get_part(design, "FRAME-ASM").node_id
		wheel = get_part(design, "WHEEL-26").node_id
		cases = [
			({"bom_node_id": wheel}, "not made by a BOM"),
			({"qty": 0}, "set the quantity"),
			({"process_loss_per": 100}, "Process Loss % must be less than 100"),
			(
				{"valuation_type": "% of Component Cost", "cost_allocation_per": 101},
				"cannot be more than 100%",
			),
			({"item_code": "FRAME-ASM", "valuation_type": "Manual"}, "cannot be its own secondary item"),
		]
		for values, message in cases:
			with self.subTest(message=message):
				design.reload()
				design.append(
					"secondary_items",
					{"bom_node_id": frame, "item_code": "STEEL-OFFCUT", "qty": 1, **values},
				)
				self.assertRaisesRegex(frappe.ValidationError, message, design.save)

		design.reload()
		add_secondary_item(design, "STEEL-OFFCUT", 1, bom=frame)
		add_secondary_item(design, "STEEL-OFFCUT", 2, bom=frame)
		self.assertRaisesRegex(frappe.ValidationError, "already a By-Product", design.save)

		design.reload()
		get_part(design, "FRAME-ASM").process_loss_percentage = 100
		self.assertRaisesRegex(frappe.ValidationError, "must be less than 100", design.save)

	def test_fractional_process_loss_of_a_whole_number_unit_is_a_problem(self):
		design = make_mapped_design()
		frame = get_part(design, "FRAME-ASM")
		frappe.db.set_value("UOM", frame.uom or "Nos", "must_be_whole_number", 1)
		frappe.db.set_value("Item", "FRAME-ASM", "stock_uom", frame.uom or "Nos")
		frame.process_loss_percentage = 5

		problems = design.get_bom_plan().get_problems()

		self.assertTrue([problem for problem in problems if "only whole numbers" in problem])

	def test_design_with_created_boms_cannot_be_changed(self):
		design = make_mapped_design()
		make_boms(design)

		design.qty = 2
		self.assertRaisesRegex(frappe.ValidationError, "new revision", design.save)

	def test_finished_good_bom_is_made_for_the_finished_good_quantity(self):
		design = make_mapped_design()
		design.qty = 2
		design.save()

		boms = make_boms(design)

		self.assertEqual(frappe.db.get_value("BOM", boms["BIKE-100"], "quantity"), 2)
		self.assertEqual(get_bom_items(boms["BIKE-100"]), {"FRAME-ASM": 2, "WHEEL-26": 4, "BOLT-M6": 4})
		self.assertEqual(frappe.db.get_value("BOM", boms["FRAME-ASM"], "quantity"), 1)
		self.assertEqual(get_bom_items(boms["FRAME-ASM"]), {"TUBE-25": 3, "BOLT-M6": 4})

	def test_part_tree_uses_edited_quantity_and_added_material(self):
		make_item("PAINT-RED", {"is_stock_item": 1, "stock_uom": "Litre"})
		design = make_mapped_design()
		get_part(design, "TUBE-25").qty = 5
		design.append(
			"items",
			{"item_code": "PAINT-RED", "qty": 0.5, "parent_node_id": get_part(design, "FRAME-ASM").node_id},
		)
		design.save()

		boms = make_boms(design)

		self.assertEqual(get_bom_items(boms["FRAME-ASM"]), {"TUBE-25": 5, "BOLT-M6": 4, "PAINT-RED": 0.5})

	def test_part_tree_leaves_out_excluded_parts_and_their_branch(self):
		design = make_mapped_design()
		get_part(design, "WHEEL-26").exclude_from_bom = 1
		get_part(design, "BOLT-M6", parent="FRAME-ASM").exclude_from_bom = 1
		get_part(design, "TUBE-25").item_code = None
		design.save()

		get_part(design, "FRAME-ASM").exclude_from_bom = 1
		design.save()
		boms = make_boms(design)

		self.assertEqual(list(boms), ["BIKE-100"])
		self.assertEqual(get_bom_items(boms["BIKE-100"]), {"BOLT-M6": 2})

	def test_part_tree_adds_quantities_of_parts_mapped_to_one_item(self):
		design = make_mapped_design()
		get_part(design, "WHEEL-26").item_code = "BOLT-M6"
		design.save()

		boms = make_boms(design)

		self.assertEqual(get_bom_items(boms["BIKE-100"]), {"FRAME-ASM": 1, "BOLT-M6": 4})

	def test_unmapped_parts_are_not_reported_as_mapped_to_one_item(self):
		design = make_mapped_design()
		get_part(design, "FRAME-ASM").item_code = None
		get_part(design, "WHEEL-26").item_code = None

		problems = design.get_bom_plan().get_problems()

		self.assertFalse([problem for problem in problems if "in the same assembly" in problem])

	def test_operation_plan_refuses_two_boms_for_one_item(self):
		design = make_mapped_design(produce_item_at_each_operation=True)
		get_part(design, "WHEEL-26").item_code = "FRAME-ASM"
		for part_number in ("FRAME-ASM", "WHEEL-26"):
			add_operation(design, "_Test Creator Welding", bom_node_id=get_part(design, part_number).node_id)

		problems = design.get_bom_plan().get_problems()

		self.assertTrue([problem for problem in problems if "Only one BOM can be made" in problem])

	def test_assemblies_of_one_item_need_the_same_raw_materials(self):
		design = make_mapped_design()
		wheel = get_part(design, "WHEEL-26")
		wheel.item_code = "FRAME-ASM"
		design.append("items", {"item_code": "TUBE-25", "qty": 1, "parent_node_id": wheel.node_id})
		design.save()

		self.assertRaisesRegex(frappe.ValidationError, "different raw materials", design.enqueue_create_boms)

	def test_assemblies_of_one_item_need_the_same_settings(self):
		make_item("STEEL-OFFCUT", {"is_stock_item": 1})
		design = make_mapped_design()
		wheel = get_part(design, "WHEEL-26")
		wheel.item_code = "FRAME-ASM"
		design.append("items", {"item_code": "TUBE-25", "qty": 3, "parent_node_id": wheel.node_id})
		design.append("items", {"item_code": "BOLT-M6", "qty": 4, "parent_node_id": wheel.node_id})
		design.save()
		message = "different operations, secondary items or process loss"

		self.assertFalse([problem for problem in design.get_bom_plan().get_problems() if message in problem])

		add_secondary_item(design, "STEEL-OFFCUT", 1, bom=get_part(design, "FRAME-ASM").node_id)
		design.save()

		self.assertRaisesRegex(frappe.ValidationError, message, design.enqueue_create_boms)

	def test_assembly_removed_from_the_bom_keeps_its_secondary_items(self):
		make_item("STEEL-OFFCUT", {"is_stock_item": 1})
		design = make_mapped_design()
		frame = get_part(design, "FRAME-ASM")
		add_secondary_item(design, "STEEL-OFFCUT", 1, bom=frame.node_id)
		design.save()

		frame.exclude_from_bom = 1
		design.save()
		boms = make_boms(design)

		self.assertEqual([row.bom_node_id for row in design.secondary_items], [frame.node_id])
		self.assertEqual(list(boms), ["BIKE-100"])
		self.assertFalse(frappe.get_doc("BOM", boms["BIKE-100"]).secondary_items)

	def test_part_mapped_to_its_own_assembly_is_refused(self):
		design = make_mapped_design()
		get_part(design, "TUBE-25").item_code = "FRAME-ASM"
		design.save()

		self.assertRaisesRegex(frappe.ValidationError, "its own assembly", design.enqueue_create_boms)

	def test_operation_plan_cost_counts_sub_assembly_materials(self):
		design = make_mapped_design(produce_item_at_each_operation=True)
		set_valuation_rates({"TUBE-25": 10, "BOLT-M6": 1, "WHEEL-26": 50})
		frame = get_part(design, "FRAME-ASM").node_id
		add_material(design, part="TUBE-25", qty=3, bom=frame)
		add_material(design, part="BOLT-M6", qty=4, bom=frame)
		add_material(design, part="FRAME-ASM", qty=1)
		add_material(design, part="WHEEL-26", qty=2)
		design.qty = 2
		design.save()

		self.assertEqual(design.raw_material_cost, ((3 * 10 + 4 * 1) + 2 * 50) * 2)

	def test_create_boms_lists_every_problem(self):
		design = make_design()
		design.manufacturing_type = "Process"
		operation = add_operation(design, "_Test Creator Welding", workstation_type="")
		add_material(design, part="TUBE-25", qty=3, operation=operation)
		add_material(design, part="BOLT-M6", qty=4, bom=get_part(design, "FRAME-ASM").node_id)
		design.submit()

		with self.assertRaises(frappe.ValidationError) as error:
			design.enqueue_create_boms()

		self.assertIn("map an item before creating its BOM", str(error.exception))
		self.assertIn("set the Workstation Type", str(error.exception))
		self.assertIn("map an item for every raw material", str(error.exception))

	def test_material_needs_exactly_one_source(self):
		design = make_design()
		design.manufacturing_type = "Process"
		design.append("materials", {"item_code": "_Test Item", "part_node_id": 1, "qty": 1})

		self.assertRaises(frappe.ValidationError, design.save)

	def test_operation_output_is_used_only_when_each_operation_makes_an_item(self):
		design = make_design()
		design.update({"manufacturing_type": "Process", "skip_semi_finished_goods": 1})
		welding = add_operation(design, "_Test Creator Welding")
		assembly = add_operation(design, "_Test Creator Assembly")
		design.append("materials", {"from_operation_id": welding, "operation_id": assembly, "qty": 1})

		self.assertRaises(frappe.ValidationError, design.save)

	def test_submit_needs_each_semi_finished_good_used_by_a_stage(self):
		design, steps = make_design_with_frame_steps()
		use_step_output(design, steps[0], steps[2])

		self.assertRaisesRegex(frappe.ValidationError, "no later operation uses", design.submit)

	def test_last_stage_can_use_semi_finished_goods_of_parallel_stages(self):
		design, steps = make_design_with_frame_steps()
		use_step_output(design, steps[0], steps[2])
		use_step_output(design, steps[1], steps[2])
		design.submit()

		self.assertEqual(design.docstatus, 1)

	def test_skipped_semi_finished_goods_need_no_stage(self):
		design, _steps = make_design_with_frame_steps(skip_semi_finished_goods=1)
		design.submit()

		self.assertEqual(design.docstatus, 1)

	def test_output_of_a_missing_operation_gives_no_item(self):
		from erpnext.manufacturing.doctype.bom_creator.operation_plan import OperationPlan

		material = frappe._dict(part_node_id=0, bom_node_id=0, from_operation_id=99, item_code=None)

		self.assertIsNone(OperationPlan(make_design()).get_material_item(material))

	def test_new_revision_keeps_edited_quantity_until_the_design_changes_it(self):
		design = make_mapped_design()
		get_part(design, "TUBE-25").qty = 5
		get_part(design, "BOLT-M6", parent="FRAME-ASM").qty = 10
		design.save()

		revision = frappe.get_doc("BOM Creator", design.make_new_revision())
		revision.design_file = make_step_file(
			BICYCLE_PRODUCTS,
			[
				link if link != ("FRAME-ASM", "BOLT-M6", 4) else ("FRAME-ASM", "BOLT-M6", 6)
				for link in BICYCLE_LINKS
			],
		)
		revision.save()

		tube = get_part(revision, "TUBE-25")
		self.assertEqual((tube.qty, tube.design_quantity), (5, 3))
		bolt = get_part(revision, "BOLT-M6", parent="FRAME-ASM")
		self.assertEqual((bolt.qty, bolt.design_quantity, bolt.change_type), (10, 6, "Quantity Changed"))

	def test_create_boms_needs_submitted_design(self):
		design = make_design()

		self.assertRaises(frappe.ValidationError, design.enqueue_create_boms)

	def test_part_model_must_be_a_supported_3d_file(self):
		for model_file, is_valid in (("/files/handle.pdf", False), ("/files/handle.glb", True)):
			design = make_design()
			design.append(
				"items",
				{
					"item_code": "_Test Item",
					"qty": 1,
					"model_file": model_file,
					"placements": '[{"position": [0, 10, 0], "quaternion": [0, 0, 0, 1]}]',
				},
			)

			if is_valid:
				design.save()
			else:
				self.assertRaises(frappe.ValidationError, design.save)

	def test_create_items_makes_items_only_for_parts_used_in_boms(self):
		design = make_design()
		design.manufacturing_type = "Process"
		add_material(design, part="TUBE-25", qty=3)
		design.save()
		design.create_items(item_group="_Test Item Group", stock_uom="Nos")

		self.assertEqual(get_part(design, "TUBE-25").item_code, "TUBE-25")
		self.assertFalse(get_part(design, "WHEEL-26").item_code)

	def test_parts_from_submitted_design_file_cannot_be_removed(self):
		design = make_submitted_design()
		design.items = [row for row in design.items if row.part_number != "WHEEL-26"]

		self.assertRaises(frappe.ValidationError, design.save)

	def test_new_revision_keeps_mapping_materials_and_shows_changes(self):
		design = make_mapped_design(produce_item_at_each_operation=True)
		add_material(design, part="TUBE-25", qty=3, bom=get_part(design, "FRAME-ASM").node_id)
		add_material(design, part="WHEEL-26", qty=2)
		design.submit()

		revision = frappe.get_doc("BOM Creator", design.make_new_revision())
		revision.design_file = make_step_file(
			{**BICYCLE_PRODUCTS, "BELL-01": "Bell"},
			[
				("BIKE-100", "BELL-01", 1),
				("BIKE-100", "FRAME-ASM", 1),
				("FRAME-ASM", "TUBE-25", 3),
				("FRAME-ASM", "BOLT-M6", 6),
				("BIKE-100", "BOLT-M6", 2),
			],
		)
		revision.save()

		self.assertEqual(revision.revision, 2)
		self.assertEqual(get_part(revision, "FRAME-ASM").item_code, "FRAME-ASM")
		self.assertEqual(get_part(revision, "BELL-01").change_type, "Added")
		self.assertEqual(get_part(revision, "BOLT-M6", parent="FRAME-ASM").change_type, "Quantity Changed")
		self.assertEqual(
			[(row.bom_node_id, row.part_node_id) for row in revision.materials],
			[(get_part(revision, "FRAME-ASM").node_id, get_part(revision, "TUBE-25").node_id)],
		)

		changes = revision.get_revision_changes()
		self.assertEqual([row["part_number"] for row in changes["added"]], ["BELL-01"])
		self.assertEqual([row["part_number"] for row in changes["removed"]], ["WHEEL-26"])
		self.assertEqual(
			[(row["path"], row["previous_quantity"], row["quantity"]) for row in changes["quantity_changed"]],
			[("FRAME-ASM > BOLT-M6", 4, 6)],
		)

		revision.submit()
		design.reload()
		self.assertEqual(design.status, "Superseded")
		self.assertRaises(frappe.ValidationError, design.make_new_revision)

	def test_assembly_cost_is_the_cost_of_its_raw_materials(self):
		design = make_mapped_design()
		set_valuation_rates({"TUBE-25": 10, "BOLT-M6": 1, "WHEEL-26": 50})
		design.qty = 2
		design.save()

		frame = get_part(design, "FRAME-ASM")
		self.assertEqual((frame.rate, frame.amount), (34, 34))
		self.assertEqual(get_part(design, "WHEEL-26").amount, 100)
		self.assertEqual(design.raw_material_cost, (34 + 100 + 2) * 2)

	def test_part_using_an_existing_bom_costs_the_bom(self):
		design = make_mapped_design()
		set_valuation_rates({"TUBE-25": 10})
		frame_bom = make_test_bom("FRAME-ASM", 2, {"TUBE-25": 6})
		frame = get_part(design, "FRAME-ASM")
		for row in design.items:
			if row.parent_node_id == frame.node_id:
				row.exclude_from_bom = 1

		frame.update({"bom_no": frame_bom, "do_not_explode": 0})
		design.save()

		self.assertEqual(get_part(design, "FRAME-ASM").rate, 30)

	def test_rates_are_converted_to_the_creator_currency(self):
		make_item("_Test Creator USD Material", {"valuation_rate": 800})
		design = make_bom_creator(
			currency="USD",
			conversion_rate=80,
			items=[{"item_code": "_Test Creator USD Material", "qty": 1}],
		)

		self.assertEqual(design.items[0].rate, 10)
		self.assertEqual(design.raw_material_cost, 10)

	def test_currency_change_refreshes_the_exchange_rate(self):
		if not frappe.db.exists("Currency", "TSR"):
			frappe.get_doc({"doctype": "Currency", "currency_name": "TSR", "enabled": 1}).insert()
		frappe.get_doc(
			{
				"doctype": "Currency Exchange",
				"date": frappe.utils.today(),
				"from_currency": "TSR",
				"to_currency": "INR",
				"exchange_rate": 50,
				"for_buying": 1,
				"for_selling": 1,
			}
		).insert()

		design = make_bom_creator(currency="USD", conversion_rate=80)
		design.currency = "TSR"
		design.save()

		self.assertEqual(design.conversion_rate, 50)

	def test_rate_is_taken_from_the_default_warehouse(self):
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		material = make_item("_Test Creator Warehouse Material", {"is_stock_item": 1}).name
		make_stock_entry(item_code=material, target="Stores - _TC", qty=10, basic_rate=100)
		make_stock_entry(item_code=material, target="Finished Goods - _TC", qty=10, basic_rate=300)

		design = make_bom_creator(
			set_rate_based_on_warehouse=1,
			default_warehouse="Stores - _TC",
			items=[{"item_code": material, "qty": 1}],
		)

		self.assertEqual(design.items[0].rate, 100)

	def test_default_source_warehouse_is_set_on_the_boms(self):
		design = make_bom_creator(
			default_warehouse="Stores - _TC", items=[{"item_code": "_Test Item", "qty": 1}]
		)
		design.submit()

		bom = make_boms(design)[design.item_code]

		self.assertEqual(frappe.db.get_value("BOM", bom, "default_source_warehouse"), "Stores - _TC")

	def test_items_from_a_bom_come_as_a_tree_for_one_unit(self):
		from erpnext.manufacturing.doctype.bom_creator.bom_creator import get_bom_tree

		kit_bom, hinge_bom = make_kit_bom()
		self.assertEqual(
			[(row["item_code"], row["qty"], row["bom_no"], row["children"]) for row in get_bom_tree(kit_bom)],
			[("_Test Creator Hinge", 1, hinge_bom, []), ("_Test Creator Plate", 3, "", [])],
		)
		hinge = get_bom_tree(kit_bom, include_sub_assemblies=True)[0]
		self.assertEqual((hinge["bom_no"], hinge["do_not_explode"]), ("", 1))
		self.assertEqual(
			[(row["item_code"], row["qty"]) for row in hinge["children"]], [("_Test Creator Pin", 2)]
		)

	def test_items_of_a_sub_assembly_bom_need_read_permission_on_it(self):
		from erpnext.manufacturing.doctype.bom_creator.bom_creator import get_bom_tree

		kit_bom, hinge_bom = make_kit_bom()

		def has_permission(doctype, ptype, doc, throw):
			if doc == hinge_bom:
				raise frappe.PermissionError

		with patch.object(frappe, "has_permission", side_effect=has_permission):
			self.assertEqual(len(get_bom_tree(kit_bom)), 2)
			self.assertRaises(frappe.PermissionError, get_bom_tree, kit_bom, include_sub_assemblies=True)

	def test_unit_of_measure_sets_stock_quantity_and_amount(self):
		material = make_item(
			"_Test Creator Box Material",
			{
				"valuation_rate": 10,
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			},
		).name
		design = make_bom_creator(items=[{"item_code": material, "qty": 3, "uom": "Box"}])

		row = design.items[0]
		self.assertEqual((row.conversion_factor, row.stock_qty, row.amount), (12, 36, 360))

	def test_changed_unit_of_measure_gets_its_own_conversion_factor(self):
		material = make_item(
			"_Test Creator Box Material",
			{
				"valuation_rate": 10,
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			},
		).name
		design = make_bom_creator(items=[{"item_code": material, "qty": 3, "uom": "Box"}])
		design.items[0].uom = "Nos"
		design.save()

		row = design.items[0]
		self.assertEqual((row.conversion_factor, row.stock_qty), (1, 3))

	def test_stock_unit_without_a_conversion_row_gets_factor_one(self):
		material = make_item(
			"_Test Creator Box Material",
			{
				"valuation_rate": 10,
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			},
		).name
		design = make_bom_creator(items=[{"item_code": material, "qty": 3, "uom": "Box"}])
		frappe.db.delete("UOM Conversion Detail", {"parent": material, "uom": "Nos"})
		design.items[0].uom = "Nos"
		design.save()

		row = design.items[0]
		self.assertEqual((row.conversion_factor, row.stock_qty), (1, 3))

	def test_parts_of_one_item_in_different_units_stay_separate_bom_rows(self):
		material = make_item(
			"_Test Creator Box Material",
			{
				"valuation_rate": 10,
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			},
		).name
		design = make_bom_creator(
			items=[
				{"item_code": material, "qty": 1, "uom": "Box"},
				{"item_code": material, "qty": 2, "uom": "Nos"},
			]
		)
		design.submit()
		boms = make_boms(design)

		self.assertEqual(
			sorted(
				(row.uom, row.qty, row.stock_qty)
				for row in frappe.get_doc("BOM", boms[design.item_code]).items
			),
			[("Box", 1, 12), ("Nos", 2, 2)],
		)

	def test_raw_material_keeps_its_own_bom(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		make_item("_Test Creator Pedal", {"is_stock_item": 1})
		pedal_bom = make_bom(item="_Test Creator Pedal", raw_materials=["_Test Item"], currency="INR")
		design = make_bom_creator(
			items=[
				{"item_code": "_Test Creator Pedal", "qty": 1, "do_not_explode": 0, "bom_no": pedal_bom.name}
			]
		)
		design.submit()

		boms = make_boms(design)

		row = frappe.db.get_value(
			"BOM Item",
			{"parent": boms[design.item_code], "item_code": "_Test Creator Pedal"},
			["bom_no", "do_not_explode"],
			as_dict=True,
		)
		self.assertEqual((row.bom_no, row.do_not_explode), (pedal_bom.name, 0))

	def test_assembly_uses_existing_bom_instead_of_a_new_one(self):
		design = make_mapped_design()
		frame_bom = make_test_bom("FRAME-ASM", 1, {"TUBE-25": 2})
		frame = get_part(design, "FRAME-ASM")
		for row in design.items:
			if row.parent_node_id == frame.node_id:
				row.exclude_from_bom = 1

		frame.update({"bom_no": frame_bom, "do_not_explode": 0})
		design.save()

		boms = make_boms(design)

		self.assertEqual(list(boms), ["BIKE-100"])
		self.assertEqual(
			frappe.db.get_value("BOM Item", {"parent": boms["BIKE-100"], "item_code": "FRAME-ASM"}, "bom_no"),
			frame_bom,
		)

	def test_existing_bom_must_belong_to_the_part_item(self):
		design = make_mapped_design()
		wheel_bom = make_test_bom("WHEEL-26", 1, {"BOLT-M6": 1})
		get_part(design, "FRAME-ASM").update({"bom_no": wheel_bom, "do_not_explode": 0})

		self.assertRaisesRegex(frappe.ValidationError, "is not an active, submitted BOM", design.save)

	def test_phantom_finished_good_must_be_a_non_stock_item(self):
		self.assertRaisesRegex(frappe.ValidationError, "Phantom BOM cannot", make_bom_creator, is_phantom=1)

		item_code = make_item("_Test Creator Phantom Kit", {"is_stock_item": 0}).name
		design = make_bom_creator(
			item_code=item_code, is_phantom=1, items=[{"item_code": "_Test Item", "qty": 1}]
		)
		design.submit()

		boms = make_boms(design)

		self.assertEqual(frappe.db.get_value("BOM", boms[item_code], "is_phantom_bom"), 1)

	def test_submitted_process_design_cannot_be_changed(self):
		design = make_mapped_design(produce_item_at_each_operation=True)
		add_material(design, part="WHEEL-26", qty=2)
		design.submit()
		design.qty = 2
		self.assertRaisesRegex(frappe.ValidationError, "process design cannot be changed", design.save)

		design = make_submitted_design()
		design.manufacturing_type = "Process"
		self.assertRaisesRegex(frappe.ValidationError, "process design cannot be changed", design.save)

	def test_finished_good_changed_after_submit_must_match_phantom_setting(self):
		design = make_submitted_design()
		design.item_code = make_item("_Test Creator Service Kit", {"is_stock_item": 0}).name

		self.assertRaisesRegex(frappe.ValidationError, "Non-phantom BOM", design.save)

	def test_discrete_operations_go_to_the_finished_good_bom(self):
		design = make_operation_design([{"operation": "_Test Operation 1"}])

		bom = frappe.get_doc("BOM", make_boms(design)[design.item_code])

		self.assertEqual((bom.with_operations, bom.track_semi_finished_goods), (1, 0))
		self.assertEqual([row.operation for row in bom.operations], ["_Test Operation 1"])
		self.assertEqual(bom.items[0].operation, "_Test Operation 1")
		self.assertEqual(bom.transfer_material_against, "Work Order")
		self.assertFalse(bom.backflush_based_on)

	def test_discrete_operation_makes_a_semi_finished_good_for_the_next_one(self):
		cut_sheet = make_item("_Test Creator Cut Sheet", {"is_stock_item": 1}).name
		design = make_operation_design(
			[{"operation": "_Test Operation 1", "output_item": cut_sheet}, {"operation": "_Test Operation 2"}]
		)

		bom = frappe.get_doc("BOM", make_boms(design)[design.item_code])

		self.assertEqual((bom.track_semi_finished_goods, bom.skip_semi_finished_goods), (1, 0))
		self.assertEqual(
			[(row.finished_good, row.is_final_finished_good) for row in bom.operations],
			[(cut_sheet, 0), (design.item_code, 1)],
		)
		self.assertEqual(
			{(row.item_code, row.operation_row_id) for row in bom.items},
			{("_Test Item", 1), (cut_sheet, 2)},
		)
		self.assertEqual(bom.transfer_material_against, "Job Card")
		self.assertFalse(bom.backflush_based_on)

	def test_discrete_work_order_with_semi_finished_goods_does_not_run_in_plant_builder(self):
		cut_sheet = make_item("_Test Creator Cut Sheet", {"is_stock_item": 1}).name
		design = make_operation_design(
			[{"operation": "_Test Operation 1", "output_item": cut_sheet}, {"operation": "_Test Operation 2"}]
		)
		bom = make_boms(design)[design.item_code]
		work_order = frappe.new_doc("Work Order", bom_no=bom, track_semi_finished_goods=1)

		self.assertFalse(work_order.is_process_manufacturing)
		self.assertEqual(get_process_manufacturing_boms([bom]), set())

	def test_discrete_operations_can_skip_semi_finished_goods(self):
		cut_sheet = make_item("_Test Creator Cut Sheet", {"is_stock_item": 1}).name
		design = make_operation_design(
			[
				{"operation": "_Test Operation 1", "output_item": cut_sheet},
				{"operation": "_Test Operation 2"},
			],
			skip_semi_finished_goods=1,
		)
		self.assertEqual([row.output_item for row in design.operations], [None, design.item_code])

		bom = frappe.get_doc("BOM", make_boms(design)[design.item_code])

		self.assertEqual((bom.track_semi_finished_goods, bom.skip_semi_finished_goods), (1, 1))
		self.assertEqual([row.finished_good for row in bom.operations], [None, design.item_code])
		self.assertEqual([(row.item_code, row.operation_row_id) for row in bom.items], [("_Test Item", 1)])

	def test_subcontracted_operation_gets_its_own_bom_and_subcontracting_bom(self):
		stitched = make_item("_Test Creator Stitched Shirt", {"is_stock_item": 1}).name
		service = make_item("_Test Creator Ironing Service", {"is_stock_item": 0}).name
		shirt = make_item(
			"_Test Creator Ironed Shirt", {"is_stock_item": 1, "is_sub_contracted_item": 1}
		).name
		design = make_operation_design(
			[
				{"operation": "_Test Operation 1", "output_item": stitched},
				{"operation": "_Test Operation 2", "is_subcontracted": 1, "service_item": service},
			],
			item_code=shirt,
		)

		bom = frappe.get_doc("BOM", make_boms(design)[shirt])
		ironing = bom.operations[1]
		subcontracting_bom = frappe.get_doc("Subcontracting BOM", {"finished_good": shirt, "is_active": 1})

		self.assertEqual((ironing.is_subcontracted, bool(ironing.bom_no)), (1, True))
		self.assertEqual(get_bom_items(ironing.bom_no), {stitched: 1})
		self.assertEqual(
			(subcontracting_bom.finished_good_bom, subcontracting_bom.service_item), (ironing.bom_no, service)
		)
		self.assertEqual(frappe.db.get_value("Item", shirt, "default_bom"), bom.name)

	def test_new_revision_replaces_the_subcontracting_bom_of_its_operation(self):
		services = [
			make_item(name, {"is_stock_item": 0}).name
			for name in ("_Test Creator Ironing", "_Test Creator Pressing")
		]
		shirt = make_item(
			"_Test Creator Pressed Shirt", {"is_stock_item": 1, "is_sub_contracted_item": 1}
		).name
		boms = []
		for service in services:
			design = make_operation_design(
				[{"operation": "_Test Operation 1", "is_subcontracted": 1, "service_item": service}],
				item_code=shirt,
			)
			boms.append(frappe.get_doc("BOM", make_boms(design)[shirt]).operations[0].bom_no)

		active = frappe.get_all(
			"Subcontracting BOM",
			filters={"finished_good": shirt, "is_active": 1},
			fields=["finished_good_bom", "service_item"],
		)
		self.assertNotEqual(boms[0], boms[1])
		self.assertEqual(
			[(row.finished_good_bom, row.service_item) for row in active], [(boms[1], services[1])]
		)

	def test_new_revision_keeps_the_service_quantity_of_the_same_service(self):
		service = make_item("_Test Creator Starching", {"is_stock_item": 0}).name
		shirt = make_item(
			"_Test Creator Starched Shirt", {"is_stock_item": 1, "is_sub_contracted_item": 1}
		).name
		operation = {"operation": "_Test Operation 1", "is_subcontracted": 1, "service_item": service}
		design = make_operation_design([dict(operation)], item_code=shirt)
		boms = [frappe.get_doc("BOM", make_boms(design)[shirt]).operations[0].bom_no]
		frappe.db.set_value(
			"Subcontracting BOM",
			{"finished_good": shirt, "is_active": 1},
			{"finished_good_qty": 4, "service_item_qty": 3},
		)
		design = make_operation_design([dict(operation)], item_code=shirt)
		boms.append(frappe.get_doc("BOM", make_boms(design)[shirt]).operations[0].bom_no)

		active = frappe.get_all(
			"Subcontracting BOM",
			filters={"finished_good": shirt, "is_active": 1},
			fields=["finished_good_bom", "finished_good_qty", "service_item_qty"],
		)
		self.assertNotEqual(boms[0], boms[1])
		self.assertEqual(
			[(row.finished_good_bom, row.finished_good_qty, row.service_item_qty) for row in active],
			[(boms[1], 4, 3)],
		)

	def test_operation_with_only_a_workstation_makes_its_bom(self):
		if not frappe.db.exists("Workstation", "_Test Creator Station"):
			frappe.get_doc({"doctype": "Workstation", "workstation_name": "_Test Creator Station"}).insert()

		design = make_operation_design(
			[
				{
					"operation": "_Test Operation 1",
					"workstation_type": "",
					"workstation": "_Test Creator Station",
				}
			]
		)
		operation = frappe.get_doc("BOM", make_boms(design)[design.item_code]).operations[0]

		self.assertEqual(operation.workstation, "_Test Creator Station")

	def test_subcontracted_operation_lists_what_it_needs(self):
		stock_service = make_item("_Test Creator Stock Service", {"is_stock_item": 1}).name
		design = make_operation_design(
			[{"operation": "_Test Operation 1", "is_subcontracted": 1, "service_item": stock_service}],
			submit=False,
		)
		design.operations[0].service_item = None
		design.save()
		problems = design.get_bom_plan().get_problems()

		self.assertTrue([problem for problem in problems if "set the Service Item" in problem])
		self.assertTrue([problem for problem in problems if "tick Is Subcontracted Item" in problem])

		design.operations[0].service_item = stock_service
		problems = design.get_bom_plan().get_problems()

		self.assertTrue([problem for problem in problems if "must be a non-stock item" in problem])

	def test_parallel_discrete_operations_share_a_sequence_and_feed_the_next_one(self):
		cut_sheet = make_item("_Test Creator Cut Sheet", {"is_stock_item": 1}).name
		bent_sheet = make_item("_Test Creator Bent Sheet", {"is_stock_item": 1}).name
		steel = make_item("_Test Creator Steel Sheet", {"is_stock_item": 1}).name
		design = make_operation_design(
			[
				{"operation": "_Test Operation 1", "output_item": cut_sheet, "is_parallel": 1},
				{"operation": "_Test Operation 2", "output_item": bent_sheet, "is_parallel": 1},
				{"operation": "_Test Operation 3"},
			],
			submit=False,
		)
		design.append("items", {"item_code": steel, "qty": 1, "operation_id": 2})
		design.save()
		design.submit()

		self.assertEqual(
			[(row.is_parallel, row.sequence_id) for row in design.operations], [(0, 1), (1, 1), (0, 2)]
		)
		bom = frappe.get_doc("BOM", make_boms(design)[design.item_code])
		self.assertEqual([row.sequence_id for row in bom.operations], [1, 1, 2])
		self.assertEqual(
			{(row.item_code, row.operation_row_id) for row in bom.items},
			{("_Test Item", 1), (steel, 2), (cut_sheet, 3), (bent_sheet, 3)},
		)

	def test_output_before_parallel_discrete_operations_is_used_once(self):
		cut_sheet = make_item("_Test Creator Cut Sheet", {"is_stock_item": 1}).name
		bent_sheet = make_item("_Test Creator Bent Sheet", {"is_stock_item": 1}).name
		drilled_bracket = make_item("_Test Creator Drilled Bracket", {"is_stock_item": 1}).name
		bracket = make_item("_Test Creator Bracket", {"is_stock_item": 1}).name
		design = make_operation_design(
			[
				{"operation": "_Test Operation 1", "output_item": cut_sheet},
				{"operation": "_Test Operation 2", "output_item": bent_sheet},
				{"operation": "_Test Operation 3", "output_item": drilled_bracket, "is_parallel": 1},
				{"operation": "_Test Operation 1"},
			],
			submit=False,
		)
		design.append("items", {"item_code": bracket, "qty": 1, "operation_id": 3})
		design.save()
		design.submit()

		bom = frappe.get_doc("BOM", make_boms(design)[design.item_code])
		self.assertEqual(
			sorted((row.item_code, row.operation_row_id, row.qty) for row in bom.items),
			sorted(
				[
					("_Test Item", 1, 1),
					(cut_sheet, 2, 1),
					(bracket, 3, 1),
					(bent_sheet, 4, 1),
					(drilled_bracket, 4, 1),
				]
			),
		)

	def test_last_discrete_operation_cannot_be_parallel(self):
		design = make_operation_design(
			[{"operation": "_Test Operation 1"}, {"operation": "_Test Operation 2", "is_parallel": 1}],
			submit=False,
		)

		self.assertIn(
			"clear Parallel Operation on the last operation", "".join(design.get_bom_plan().get_problems())
		)

	def test_operations_are_cleared_without_with_operations(self):
		design = make_operation_design([{"operation": "_Test Operation 1"}], submit=False)
		design.update({"with_operations": 0, "skip_semi_finished_goods": 1})
		design.save()

		self.assertEqual(
			(len(design.operations), design.items[0].operation_id, design.skip_semi_finished_goods),
			(0, 0, 0),
		)

	def test_part_operation_must_belong_to_its_assembly(self):
		design = make_operation_design([{"operation": "_Test Operation 1"}], submit=False)
		design.items[0].operation_id = 9

		self.assertRaisesRegex(frappe.ValidationError, "not an operation of its assembly", design.save)

	def test_rows_name_their_assembly_and_its_last_operation_makes_it(self):
		make_item("STEEL-OFFCUT", {"is_stock_item": 1})
		design = make_mapped_design()
		frame = get_part(design, "FRAME-ASM")
		design.with_operations = 1
		add_operation(design, "_Test Operation 1", output_item="BIKE-100")
		add_operation(design, "_Test Operation 2")
		add_operation(design, "_Test Operation 1", bom_node_id=frame.node_id)
		add_secondary_item(design, "STEEL-OFFCUT", 0.5, bom=frame.node_id)
		design.save()

		frame_name = frame.part_name or frame.part_number
		self.assertEqual(
			[(row.assembly, row.output_item) for row in design.operations],
			[(design.design_name, None), (design.design_name, "BIKE-100"), (frame_name, "FRAME-ASM")],
		)
		self.assertEqual(design.secondary_items[0].assembly, frame_name)

	def test_phantom_design_cannot_have_operations(self):
		kit = make_item("_Test Creator Phantom Kit", {"is_stock_item": 0}).name

		self.assertRaisesRegex(
			frappe.ValidationError,
			"phantom BOM cannot have operations",
			make_bom_creator,
			item_code=kit,
			is_phantom=1,
			with_operations=1,
		)

	def test_new_design_with_operations_needs_operations_enabled(self):
		kit = make_item("_Test Creator Phantom Kit", {"is_stock_item": 0}).name

		with operations_and_job_cards_disabled():
			for values in ({"manufacturing_type": "Process"}, {"with_operations": 1}):
				with self.subTest(values=values):
					self.assertRaisesRegex(
						frappe.ValidationError, "Enable Operations & Job Cards", make_bom_creator, **values
					)

			make_bom_creator(items=[{"item_code": "_Test Item", "qty": 1}])
			make_bom_creator(item_code=kit, is_phantom=1, items=[{"item_code": "_Test Item", "qty": 1}])

	def test_design_with_operations_saves_after_operations_disabled(self):
		design = make_bom_creator(with_operations=1, items=[{"item_code": "_Test Item", "qty": 1}])

		with operations_and_job_cards_disabled():
			design.save()
			design.with_operations = 0
			design.save()

			design.with_operations = 1
			self.assertRaisesRegex(frappe.ValidationError, "Enable Operations & Job Cards", design.save)

	def test_boms_are_created_in_the_background_from_the_saved_creator(self):
		from frappe.handler import run_doc_method

		design = make_mapped_design()
		posted = design.as_dict()
		posted["qty"] = 7
		frappe.local.request = frappe._dict(method="POST")
		self.addCleanup(delattr, frappe.local, "request")

		with patch.object(frappe, "enqueue_doc") as enqueue_doc:
			frappe.local.response = frappe._dict(docs=[])
			run_doc_method("enqueue_create_boms", docs=json.dumps(posted, default=str))

		self.assertEqual(enqueue_doc.call_args.args, ("BOM Creator", design.name, "create_boms"))
		self.assertEqual(
			frappe.db.get_value("BOM Creator", design.name, ["status", "qty"]), ("In Progress", 1)
		)

	def test_failed_run_keeps_the_error_and_a_later_run_clears_it(self):
		from erpnext.manufacturing.doctype.bom_creator.part_tree_plan import PartTreePlan

		design = make_mapped_design()
		failure = frappe.ValidationError("Item TUBE-25 is disabled")
		with (
			patch.object(PartTreePlan, "make_boms", side_effect=failure),
			patch.object(frappe.db, "rollback"),
		):
			design.create_boms()

		self.assertEqual(frappe.db.get_value("BOM Creator", design.name, "status"), "Failed")
		self.assertIn(
			"Item TUBE-25 is disabled", frappe.db.get_value("BOM Creator", design.name, "error_log")
		)

		design.reload()
		design.create_boms()
		self.assertEqual(
			frappe.db.get_value("BOM Creator", design.name, ["status", "error_log"]), ("Completed", None)
		)

	def test_finished_run_does_not_stay_in_progress(self):
		from erpnext.manufacturing.doctype.bom_creator.part_tree_plan import PartTreePlan

		design = make_mapped_design()
		with patch.object(PartTreePlan, "make_boms"), patch.object(
			PartTreePlan, "has_all_boms", return_value=False
		):
			design.create_boms()

		self.assertEqual(frappe.db.get_value("BOM Creator", design.name, "status"), "Submitted")

	def test_saving_a_submitted_design_refreshes_its_status(self):
		from erpnext.manufacturing.doctype.bom_creator.part_tree_plan import PartTreePlan

		design = make_mapped_design()
		make_boms(design)
		self.assertEqual(design.status, "Completed")

		with patch.object(PartTreePlan, "has_all_boms", return_value=False):
			design.save()

		self.assertEqual(frappe.db.get_value("BOM Creator", design.name, "status"), "Submitted")

	def test_create_boms_needs_permission_to_submit_boms(self):
		design = make_mapped_design()

		def has_permission(doctype, *args, **kwargs):
			if doctype == "BOM":
				raise frappe.PermissionError
			return True

		with patch.object(frappe, "has_permission", side_effect=has_permission):
			self.assertRaises(frappe.PermissionError, design.enqueue_create_boms)

	def test_part_added_to_a_submitted_revision_is_marked_added(self):
		design = make_mapped_design()
		revision = frappe.get_doc("BOM Creator", design.make_new_revision())
		revision.submit()
		revision.append(
			"items",
			{"item_code": "_Test Item", "part_name": "_Test Item", "qty": 1, "source": "Manual"},
		)
		revision.save()

		self.assertEqual(revision.items[-1].change_type, "Added")

	def test_cancelling_a_revision_reopens_the_previous_revision(self):
		design = make_mapped_design()
		revision = frappe.get_doc("BOM Creator", design.make_new_revision())
		revision.submit()
		self.assertEqual(frappe.db.get_value("BOM Creator", design.name, "status"), "Superseded")

		revision.cancel()

		self.assertEqual(frappe.db.get_value("BOM Creator", design.name, "status"), "Submitted")

	def test_revision_changes_need_read_permission_on_the_previous_revision(self):
		design = make_mapped_design()
		revision = frappe.get_doc("BOM Creator", design.make_new_revision())

		def has_permission(doctype, ptype=None, doc=None, **kwargs):
			if doc == design.name:
				raise frappe.PermissionError
			return True

		with patch.object(frappe, "has_permission", side_effect=has_permission):
			self.assertRaises(frappe.PermissionError, revision.get_revision_changes)

	def test_cancelling_the_top_bom_reopens_the_creator_and_keeps_sub_assembly_boms(self):
		design = make_mapped_design()
		boms = make_boms(design)

		frappe.get_doc("BOM", boms["BIKE-100"]).cancel()
		self.assertEqual(frappe.db.get_value("BOM Creator", design.name, "status"), "Submitted")

		design.reload()
		new_boms = make_boms(design)
		self.assertEqual(new_boms["FRAME-ASM"], boms["FRAME-ASM"])
		self.assertNotEqual(new_boms["BIKE-100"], boms["BIKE-100"])
		self.assertEqual(design.status, "Completed")

	def test_new_design_file_keeps_the_mapping_of_each_repeated_part(self):
		bolts = [
			make_item(code, {"is_stock_item": 1}).name
			for code in ("_Test Creator Bolt A", "_Test Creator Bolt B")
		]
		content = "Level,Part Number,Quantity\n1,FRAME-ASM,1\n2,BOLT-M6,2\n2,BOLT-M6,3\n"
		design = make_bom_creator(design_file=make_csv_file(content))
		for row, item_code in zip(get_parts(design, "BOLT-M6"), bolts, strict=True):
			row.item_code = item_code
		design.save()

		design.design_file = make_csv_file(content + "1,WHEEL-26,2\n")
		design.save()

		self.assertEqual(
			[(row.item_code, row.qty) for row in get_parts(design, "BOLT-M6")], [(bolts[0], 2), (bolts[1], 3)]
		)

	def test_new_design_file_keeps_secondary_items_and_process_loss_of_each_assembly(self):
		make_item("STEEL-OFFCUT", {"is_stock_item": 1})
		design = make_design()
		for part in design.items:
			part.item_code = make_item(part.part_number, {"is_stock_item": 1}).name
		frame = get_part(design, "FRAME-ASM")
		frame.process_loss_percentage = 5
		add_secondary_item(design, "STEEL-OFFCUT", 1, bom=frame.node_id)
		design.save()

		design.design_file = make_step_file(
			{**BICYCLE_PRODUCTS, "BELL-01": "Bell"}, [("BIKE-100", "BELL-01", 1), *BICYCLE_LINKS]
		)
		design.save()

		moved_frame = get_part(design, "FRAME-ASM")
		self.assertNotEqual(moved_frame.node_id, frame.node_id)
		self.assertEqual(moved_frame.process_loss_percentage, 5)
		self.assertEqual(
			[(row.bom_node_id, row.item_code) for row in design.secondary_items],
			[(moved_frame.node_id, "STEEL-OFFCUT")],
		)

		design.design_file = make_step_file(BICYCLE_PRODUCTS, [("BIKE-100", "WHEEL-26", 2)])
		design.save()

		self.assertFalse(design.secondary_items)

	def test_parts_check_on_update_after_submit_needs_no_previous_version(self):
		design = frappe.get_doc("BOM Creator", make_submitted_design().name)

		design.validate_cad_parts_unchanged()

	def test_cancelled_design_gets_status_cancelled(self):
		design = make_submitted_design()
		design.cancel()

		self.assertEqual(frappe.db.get_value("BOM Creator", design.name, "status"), "Cancelled")

	def test_create_boms_waits_for_a_running_job_and_retries_a_stuck_one(self):
		design = make_mapped_design()
		design.db_set("status", "In Progress")
		job_check = "erpnext.manufacturing.doctype.bom_creator.bom_creator.is_job_enqueued"

		with patch(job_check, return_value=True):
			self.assertRaisesRegex(frappe.ValidationError, "being created", design.enqueue_create_boms)

		with patch(job_check, return_value=False), patch.object(frappe, "enqueue_doc") as enqueue_doc:
			design.enqueue_create_boms()

		self.assertEqual(enqueue_doc.call_args.kwargs["job_id"], design.create_boms_job_id)

	def test_migration_finds_old_designs_that_have_a_naming_series(self):
		from erpnext.patches.v16_0.move_bom_creator_items_to_part_tree import get_creators

		design = make_design()
		self.assertEqual(design.naming_series, "BOM-CRE-.YYYY.-")
		self.assertEqual([creator.name for creator in get_creators([design.name])], [design.name])

	def test_migration_finds_old_designs_without_rows(self):
		from erpnext.patches.v16_0.move_bom_creator_items_to_part_tree import get_creators

		design = make_bom_creator()
		design.db_set("design_name", None)
		self.assertIn(design.name, [creator.name for creator in get_creators([])])

	def test_migrated_tree_marks_assemblies_as_expandable(self):
		from erpnext.patches.v16_0.move_bom_creator_items_to_part_tree import get_item_updates

		rows = [
			frappe._dict(name="frame", fg_reference_id="BOM-CRE-OLD", item_code="FRAME-ASM", qty=2),
			frappe._dict(
				name="tube", fg_reference_id="frame", item_code="TUBE-25", qty=6, rate=5, base_rate=10
			),
		]
		updates = get_item_updates(frappe._dict(name="BOM-CRE-OLD", qty=2), rows)

		self.assertEqual((updates["frame"]["is_expandable"], updates["tube"]["is_expandable"]), (1, 0))
		self.assertEqual([updates["tube"][field] for field in ("qty", "amount", "base_amount")], [3, 15, 30])

	def test_item_matcher_maps_a_part_number_written_without_punctuation(self):
		make_item("ZPH100", {"item_name": "Zephyr Plate"})
		make_item("_Test Zephyr Other Plate", {"item_name": "Plate"})

		self.assertEqual(
			get_item_match(part_number="ZPH-100", part_name="Plate"),
			{"item_code": "ZPH100", "score": 100, "matched_on": "Item Code", "is_selected": True},
		)

	def test_item_matcher_ticks_an_item_name_with_the_words_in_another_order(self):
		item = make_item("_Test Zephyr Bracket", {"item_name": "Bracket Zephyr Steel 2 mm"}).name
		match = get_item_match(part_number="ZB-77", part_name="Zephyr Steel Bracket 2mm")

		self.assertEqual(
			(match["item_code"], match["matched_on"], match["is_selected"]), (item, "Item Name", True)
		)

	def test_item_matcher_does_not_tick_an_item_with_other_numbers(self):
		make_item("ZEPHYR-SEAT-POST-30")
		match = get_item_match(part_number="ZEPHYRSEATPOST31", part_name="Seat Post")

		self.assertEqual((match["item_code"], match["is_selected"]), ("ZEPHYR-SEAT-POST-30", False))
		self.assertLess(match["score"], 90)

	def test_item_matcher_ticks_a_number_written_with_a_leading_zero(self):
		make_item("ZEPHYR-SEAT-LUG-01")
		match = get_item_match(part_number="ZEPHYRSEATLUG1", part_name="Seat Lug")

		self.assertEqual((match["item_code"], match["is_selected"]), ("ZEPHYR-SEAT-LUG-01", True))

	def test_item_matcher_does_not_tick_one_of_two_equal_matches(self):
		for item_code in ("_Test Zephyr Clamp A", "_Test Zephyr Clamp B"):
			make_item(item_code, {"item_name": "Zephyr Saddle Clamp"})
		match = get_item_match(part_number="ZSC-1", part_name="Zephyr Saddle Clamp")

		self.assertEqual((match["score"], match["is_selected"]), (100, False))

	def test_item_matcher_suggests_a_description_match_without_ticking_it(self):
		item = make_item(
			"_Test Zephyr Lever",
			{"item_name": "Zephyr Lever", "description": "<p>Zephyr brake lever for the left hand</p>"},
		).name
		match = get_item_match(part_number="ZBL-9", part_name="Zephyr Brake Lever")

		self.assertEqual(
			(match["item_code"], match["matched_on"], match["is_selected"]), (item, "Description", False)
		)

	def test_item_matcher_reuses_the_item_of_the_part_in_an_earlier_design(self):
		design = make_design()
		item = make_item("_Test Zephyr Tube", {"is_stock_item": 1}).name
		get_part(design, "TUBE-25").item_code = item
		design.save()

		self.assertEqual(
			get_item_match(part_number="TUBE-25", part_name="Frame Tube"),
			{"item_code": item, "score": 100, "matched_on": "Earlier Design", "is_selected": True},
		)

	def test_item_matcher_skips_designs_the_user_cannot_read(self):
		design = make_design()
		item = make_item("_Test Zephyr Hidden Tube", {"is_stock_item": 1}).name
		get_part(design, "TUBE-25").item_code = item
		design.save()
		user = make_manufacturing_user()
		frappe.permissions.add_user_permission("BOM Creator", make_design().name, user)
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(user)

		match = get_item_match(part_number="TUBE-25", part_name="Frame Tube") or {}
		self.assertNotEqual(match.get("item_code"), item)

	def test_item_matcher_skips_items_the_user_cannot_read(self):
		make_item("ZPH200", {"item_name": "Zephyr Hidden Plate"})
		user = make_manufacturing_user()
		frappe.permissions.add_user_permission("Item", make_item("_Test Zephyr Visible Item").name, user)
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user(user)

		self.assertIsNone(get_item_match(part_number="ZPH-200", part_name="Zephyr Hidden Plate"))

	def test_item_matcher_skips_a_part_without_a_close_item(self):
		self.assertIsNone(get_item_match(part_number="QX-0", part_name="Qwyzzle Gnarf"))

	def test_suggested_items_skip_mapped_and_excluded_parts(self):
		design = make_design()
		for part_number in ("FRAME-ASM", "TUBE-25", "BOLT-M6", "WHEEL-26"):
			make_item(part_number, {"is_stock_item": 1})
		get_part(design, "FRAME-ASM").item_code = "FRAME-ASM"
		get_part(design, "WHEEL-26").exclude_from_bom = 1
		design.save()

		suggested_rows = set(design.get_suggested_items())
		self.assertEqual(
			sorted(row.part_number for row in design.items if row.name in suggested_rows),
			["BOLT-M6", "BOLT-M6", "TUBE-25"],
		)


def make_step_content(products: dict, links: list) -> str:
	entities = ["#1=APPLICATION_CONTEXT('automotive design');", "#2=PRODUCT_CONTEXT('',#1,'mechanical');"]
	definitions = {}
	for index, (part_number, part_name) in enumerate(products.items()):
		entity_id = 10 * (index + 1)
		entities += [
			f"#{entity_id}=PRODUCT('{part_number}','{part_name}','',(#2));",
			f"#{entity_id + 1}=PRODUCT_DEFINITION_FORMATION('','',#{entity_id});",
			f"#{entity_id + 2}=PRODUCT_DEFINITION('design','',#{entity_id + 1},#1);",
		]
		definitions[part_number] = entity_id + 2

	entity_id = 1000
	for parent, child, quantity in links:
		for _index in range(quantity):
			entity_id += 1
			entities.append(
				f"#{entity_id}=NEXT_ASSEMBLY_USAGE_OCCURRENCE('NAUO{entity_id}','','',"
				f"#{definitions[parent]},#{definitions[child]},$);"
			)

	return "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n" + "\n".join(entities) + "\nENDSEC;\nEND-ISO-10303-21;\n"


def make_step_file(products: dict, links: list) -> str:
	file = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{frappe.generate_hash(length=8)}.step",
			"content": make_step_content(products, links),
			"is_private": 1,
		}
	).insert()
	return file.file_url


def make_csv_file(content: str) -> str:
	file = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{frappe.generate_hash(length=8)}.csv",
			"content": content,
			"is_private": 1,
		}
	).insert()
	return file.file_url


def make_kit_bom() -> tuple[str, str]:
	for item_code in ("_Test Creator Kit", "_Test Creator Hinge", "_Test Creator Pin", "_Test Creator Plate"):
		make_item(item_code, {"is_stock_item": 1, "valuation_rate": 10})

	hinge_bom = make_test_bom("_Test Creator Hinge", 2, {"_Test Creator Pin": 4})
	kit_bom = make_test_bom(
		"_Test Creator Kit",
		1,
		{"_Test Creator Hinge": 1, "_Test Creator Plate": 3},
		{"_Test Creator Hinge": hinge_bom},
	)
	return kit_bom, hinge_bom


def make_bom_creator(**values):
	item_code = values.pop("item_code", None) or make_item("_Test Creator Product", {"is_stock_item": 1}).name
	return frappe.get_doc(
		{"doctype": "BOM Creator", "company": "_Test Company", "item_code": item_code, **values}
	).insert()


def make_operation_design(operations: list[dict], submit: bool = True, item_code=None, **values):
	design = make_bom_creator(
		item_code=item_code,
		with_operations=1,
		items=[{"item_code": "_Test Item", "qty": 1}],
		**values,
	)
	for row in operations:
		add_operation(design, row.pop("operation"), **row)

	design.items[0].operation_id = 1
	design.save()
	if submit:
		design.submit()

	return design


def make_design():
	return frappe.get_doc(
		{
			"doctype": "BOM Creator",
			"company": "_Test Company",
			"item_code": make_item("BIKE-100", {"is_stock_item": 1}).name,
			"design_file": make_step_file(BICYCLE_PRODUCTS, BICYCLE_LINKS),
		}
	).insert()


def make_submitted_design():
	design = make_design()
	design.submit()
	return design


def make_mapped_design(produce_item_at_each_operation: bool = False):
	design = make_design() if produce_item_at_each_operation else make_submitted_design()
	design.manufacturing_type = "Process" if produce_item_at_each_operation else "Discrete"
	for part in design.items:
		part.item_code = make_item(part.part_number, {"is_stock_item": 1}).name

	design.save()
	return design


def make_design_with_frame_steps(skip_semi_finished_goods: int = 0):
	design = make_design()
	design.update({"manufacturing_type": "Process", "skip_semi_finished_goods": skip_semi_finished_goods})
	for part in design.items:
		part.item_code = make_item(part.part_number, {"is_stock_item": 1}).name

	frame = get_part(design, "FRAME-ASM").node_id
	steps = [
		add_operation(
			design,
			operation,
			bom_node_id=frame,
			output_item=make_item(f"{operation} Output", {"is_stock_item": 1}).name,
		)
		for operation in ("_Test Creator Cutting", "_Test Creator Welding")
	]
	steps.append(add_operation(design, "_Test Creator Painting", bom_node_id=frame))
	add_material(design, part="TUBE-25", qty=3, operation=steps[0], bom=frame)
	add_material(design, part="BOLT-M6", qty=4, operation=steps[1], bom=frame)
	design.save()
	return design, steps


def use_step_output(design, from_step: int, to_step: int):
	design.append(
		"materials",
		{
			"bom_node_id": get_part(design, "FRAME-ASM").node_id,
			"from_operation_id": from_step,
			"operation_id": to_step,
			"qty": 1,
		},
	)


def make_boxed_item(units_per_box: float) -> str:
	return make_item(
		properties={
			"is_stock_item": 1,
			"stock_uom": "Nos",
			"uoms": [
				{"uom": "Nos", "conversion_factor": 1},
				{"uom": "Box", "conversion_factor": units_per_box},
			],
		}
	).name


def make_test_bom(item_code: str, quantity: float, materials: dict, boms: dict | None = None) -> str:
	bom = frappe.get_doc(
		{
			"doctype": "BOM",
			"item": item_code,
			"company": "_Test Company",
			"currency": "INR",
			"quantity": quantity,
			"items": [
				{"item_code": code, "qty": qty, "bom_no": (boms or {}).get(code, "")}
				for code, qty in materials.items()
			],
		}
	).insert()
	bom.submit()
	return bom.name


def set_valuation_rates(rates: dict):
	for item_code, rate in rates.items():
		frappe.db.set_value("Item", item_code, "valuation_rate", rate)


def add_operation(design, operation: str, workstation_type: str = "_Test Creator Bench", **values) -> int:
	if workstation_type and not frappe.db.exists("Workstation Type", workstation_type):
		frappe.get_doc({"doctype": "Workstation Type", "workstation_type": workstation_type}).insert()

	if not frappe.db.exists("Operation", operation):
		frappe.get_doc({"doctype": "Operation", "name": operation}).insert()

	operation_id = len(design.operations) + 1
	design.append(
		"operations",
		{
			"operation_id": operation_id,
			"operation": operation,
			"workstation_type": workstation_type,
			"time_in_mins": 30,
			**values,
		},
	)
	return operation_id


def add_material(design, part: str, qty: float, operation: int = 0, bom: int = 0):
	design.append(
		"materials",
		{
			"bom_node_id": bom,
			"operation_id": operation,
			"part_node_id": get_part(design, part).node_id,
			"qty": qty,
		},
	)


def add_secondary_item(design, item_code: str, qty: float, bom: int = 0, **values):
	return design.append(
		"secondary_items",
		{
			"bom_node_id": bom,
			"item_code": item_code,
			"qty": qty,
			"secondary_item_type": "By-Product",
			**values,
		},
	)


def make_boms(design) -> dict:
	design.create_boms()
	design.reload()
	return dict(
		frappe.get_all(
			"BOM",
			filters={"bom_creator": design.name, "docstatus": 1},
			fields=["item", "name"],
			order_by="creation",
			as_list=True,
		)
	)


def make_manufacturing_user() -> str:
	user = "test_bom_creator_matcher@example.com"
	if not frappe.db.exists("User", user):
		frappe.get_doc(
			{
				"doctype": "User",
				"email": user,
				"first_name": "BOM Creator",
				"send_welcome_email": 0,
				"roles": [{"role": "Manufacturing User"}],
			}
		).insert()
	return user


def get_item_match(**part) -> dict | None:
	return ItemMatcher([frappe._dict(name="part", **part)]).get_matches().get("part")


def get_part(design, part_number: str, parent: str | None = None):
	parent_node_ids = {row.node_id for row in design.items if row.part_number == parent}
	return next(
		row
		for row in design.items
		if row.part_number == part_number and (not parent or row.parent_node_id in parent_node_ids)
	)


def get_parts(design, part_number: str) -> list:
	return [row for row in design.items if row.part_number == part_number]


def get_bom_items(bom: str) -> dict:
	return {row.item_code: row.qty for row in frappe.get_doc("BOM", bom).items}
