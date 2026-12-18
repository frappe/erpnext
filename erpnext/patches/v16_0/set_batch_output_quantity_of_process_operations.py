import frappe
from frappe.query_builder import Case, DocType
from frappe.utils import create_batch, flt


def execute():
	"""Fill the Output Quantity for the batch, which the Operations table of a draft process design shows."""
	rows = get_process_operations()
	last_idx = {row.parent: row.idx for row in rows}
	quantities = {
		row.name: flt(row.output_quantity) * flt(row.qty)
		for row in rows
		if row.idx == last_idx[row.parent] or (row.output_item and not row.skip_semi_finished_goods)
	}

	operation = DocType("BOM Creator Operation")
	for names in create_batch(list(quantities), 500):
		case = Case()
		for name in names:
			case = case.when(operation.name == name, quantities[name])
		frappe.qb.update(operation).set(operation.batch_output_quantity, case).where(
			operation.name.isin(names)
		).run()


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
			& (creator.docstatus == 0)
		)
		.orderby(operation.parent)
		.orderby(operation.idx)
		.run(as_dict=True)
	)
