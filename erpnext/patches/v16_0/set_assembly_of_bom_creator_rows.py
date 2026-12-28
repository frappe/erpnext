from collections import defaultdict

import frappe
from frappe.query_builder import DocType


def execute():
	"""Name the assembly of each operation and secondary item of a draft BOM Creator, which the tables show.
	The last operation of an assembly in a discrete design makes the item of the assembly."""
	for doctype in ("BOM Creator Operation", "BOM Creator Secondary Item"):
		rows = get_rows(doctype)
		set_values(doctype, "assembly", {row.name: get_assembly(row) for row in rows})
		if doctype == "BOM Creator Operation":
			set_values(doctype, "output_item", get_last_operation_outputs(rows))


def get_assembly(row) -> str | None:
	return row.part_name or row.part_number if row.bom_node_id else row.design_name


def get_last_operation_outputs(rows: list) -> dict:
	last_rows = {(row.parent, row.bom_node_id): row for row in rows if row.manufacturing_type != "Process"}
	return {row.name: row.part_item_code if row.bom_node_id else row.item_code for row in last_rows.values()}


def set_values(doctype: str, fieldname: str, values: dict):
	names_by_value = defaultdict(list)
	for name, value in values.items():
		if value:
			names_by_value[value].append(name)

	table = DocType(doctype)
	for value, names in names_by_value.items():
		frappe.qb.update(table).set(table[fieldname], value).where(table.name.isin(names)).run()


def get_rows(doctype: str) -> list:
	row = DocType(doctype)
	creator = DocType("BOM Creator")
	part = DocType("BOM Creator Item")
	return (
		frappe.qb.from_(row)
		.join(creator)
		.on(creator.name == row.parent)
		.left_join(part)
		.on(
			(part.parent == row.parent)
			& (part.parenttype == "BOM Creator")
			& (part.node_id == row.bom_node_id)
		)
		.select(
			row.name,
			row.parent,
			row.bom_node_id,
			creator.design_name,
			creator.item_code,
			creator.manufacturing_type,
			part.part_name,
			part.part_number,
			part.item_code.as_("part_item_code"),
		)
		.where((row.parenttype == "BOM Creator") & (creator.docstatus == 0))
		.orderby(row.parent)
		.orderby(row.idx)
		.run(as_dict=True)
	)
