import frappe
from frappe.query_builder import DocType
from frappe.utils import flt


def execute():
	"""Fill the Output Quantity for the batch, which the Operations table of a process design shows."""
	rows = get_process_operations()
	last_idx = {row.parent: row.idx for row in rows}
	for row in rows:
		makes_item = row.idx == last_idx[row.parent] or (row.output_item and not row.skip_semi_finished_goods)
		if makes_item:
			frappe.db.set_value(
				"BOM Creator Operation",
				row.name,
				"batch_output_quantity",
				flt(row.output_quantity) * flt(row.qty),
				update_modified=False,
			)


def get_process_operations() -> list:
	operation = DocType("BOM Creator Operation")
	creator = DocType("BOM Creator")
	return (
		frappe.qb.from_(operation)
		.join(creator)
		.on(creator.name == operation.parent)
		.select(
			operation.name,
			operation.parent,
			operation.idx,
			operation.output_item,
			operation.output_quantity,
			creator.qty,
			creator.skip_semi_finished_goods,
		)
		.where(
			(operation.parenttype == "BOM Creator")
			& (operation.parentfield == "operations")
			& (operation.bom_node_id == 0)
			& (creator.manufacturing_type == "Process")
		)
		.orderby(operation.parent)
		.orderby(operation.idx)
		.run(as_dict=True)
	)
