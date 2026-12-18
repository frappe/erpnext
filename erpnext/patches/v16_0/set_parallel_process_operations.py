import frappe
from frappe.query_builder import DocType


def execute():
	"""An operation of a process design that shares the Sequence ID of the row above it runs in parallel.
	Only designs that can still create BOMs: drafts, and submitted designs whose BOMs are not made yet."""
	operation = DocType("BOM Creator Operation")
	previous = DocType("BOM Creator Operation").as_("previous")
	creator = DocType("BOM Creator")
	names = (
		frappe.qb.from_(operation)
		.join(creator)
		.on(creator.name == operation.parent)
		.join(previous)
		.on(
			(previous.parent == operation.parent)
			& (previous.parentfield == operation.parentfield)
			& (previous.idx == operation.idx - 1)
		)
		.select(operation.name)
		.where(
			(operation.parenttype == "BOM Creator")
			& (operation.parentfield == "operations")
			& (creator.manufacturing_type == "Process")
			& (
				(creator.docstatus == 0)
				| ((creator.docstatus == 1) & creator.status.isin(["Submitted", "In Progress", "Failed"]))
			)
			& (operation.bom_node_id == 0)
			& (previous.bom_node_id == 0)
			& (operation.sequence_id > 0)
			& (operation.sequence_id == previous.sequence_id)
		)
		.run(pluck=True)
	)
	if names:
		frappe.qb.update(operation).set(operation.is_parallel, 1).where(operation.name.isin(names)).run()
