import frappe
from frappe.query_builder import DocType


def execute():
	if frappe.db.has_column("BOM Creator", "track_semi_finished_goods"):
		set_process_designs()

	if frappe.db.has_column("BOM Creator", "routing") and frappe.db.has_column(
		"BOM Creator Item", "operation"
	):
		for design in get_designs_with_operations():
			add_operations(design)


def set_process_designs():
	"""Process designs have stages and a formula, and no parts."""
	creator = DocType("BOM Creator")
	part = DocType("BOM Creator Item")
	designs_with_parts = frappe.qb.from_(part).select(part.parent).where(part.parenttype == "BOM Creator")
	(
		frappe.qb.update(creator)
		.set(creator.manufacturing_type, "Process")
		.set(creator.with_operations, 1)
		.where((creator.track_semi_finished_goods == 1) & creator.name.notin(designs_with_parts))
		.run()
	)


def get_designs_with_operations() -> list:
	creator = DocType("BOM Creator")
	part = DocType("BOM Creator Item")
	designs_with_part_operations = (
		frappe.qb.from_(part)
		.select(part.parent)
		.where((part.parenttype == "BOM Creator") & part.operation.isnotnull() & (part.operation != ""))
	)
	return (
		frappe.qb.from_(creator)
		.select(creator.name, creator.routing)
		.where(
			(creator.manufacturing_type != "Process")
			& (
				(creator.routing.isnotnull() & (creator.routing != ""))
				| creator.name.isin(designs_with_part_operations)
			)
		)
		.run(as_dict=True)
	)


def add_operations(design):
	"""The routing becomes the operations of the finished good, and each part keeps its operation."""
	if frappe.db.exists("BOM Creator Operation", {"parent": design.name, "parenttype": "BOM Creator"}):
		return

	operations = get_routing_operations(design.routing) if design.routing else []
	parts = get_parts_with_operations(design.name)
	names = [row.operation for row in operations]
	for row in parts:
		if row.operation not in names:
			names.append(row.operation)
			operations.append(frappe._dict(operation=row.operation))

	for operation_id, row in enumerate(operations, start=1):
		frappe.get_doc(
			{
				"doctype": "BOM Creator Operation",
				"parent": design.name,
				"parenttype": "BOM Creator",
				"parentfield": "operations",
				"idx": operation_id,
				"operation_id": operation_id,
				"bom_node_id": 0,
				"operation": row.operation,
				"workstation_type": row.workstation_type,
				"time_in_mins": row.time_in_mins,
				"output_quantity": 1,
			}
		).db_insert()

	frappe.db.set_value("BOM Creator", design.name, "with_operations", 1, update_modified=False)
	for row in parts:
		if not row.parent_node_id:
			frappe.db.set_value(
				"BOM Creator Item",
				row.name,
				"operation_id",
				names.index(row.operation) + 1,
				update_modified=False,
			)


def get_routing_operations(routing: str) -> list:
	operations = frappe.get_all(
		"BOM Operation",
		filters={"parent": routing, "parenttype": "Routing"},
		fields=["operation", "workstation", "workstation_type", "time_in_mins"],
		order_by="idx",
	)
	for row in operations:
		if not row.workstation_type and row.workstation:
			row.workstation_type = frappe.db.get_value("Workstation", row.workstation, "workstation_type")

	return operations


def get_parts_with_operations(design: str) -> list:
	part = DocType("BOM Creator Item")
	return (
		frappe.qb.from_(part)
		.select(part.name, part.operation, part.parent_node_id)
		.where((part.parent == design) & (part.parenttype == "BOM Creator"))
		.where(part.operation.isnotnull() & (part.operation != ""))
		.orderby(part.idx)
		.run(as_dict=True)
	)
