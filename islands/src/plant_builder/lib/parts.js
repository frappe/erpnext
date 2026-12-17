import { num } from "./format";

export const childrenOf = (items, nodeId) => items.filter((row) => num(row.parent_node_id) === nodeId);

export const stagesOf = (operations, nodeId) => operations.filter((row) => num(row.bom_node_id) === nodeId);

export const hasChildren = (items, part) => items.some((row) => num(row.parent_node_id) === part.node_id);

export function usesExistingBom(items, part) {
	const hasParts = childrenOf(items, part.node_id).some((row) => !row.exclude_from_bom);
	return Boolean(part.bom_no && !part.do_not_explode && !part.exclude_from_bom && !hasParts);
}

export function pathTo(items, nodeId) {
	const byNode = Object.fromEntries(items.map((row) => [row.node_id, row]));
	const path = [];
	for (let row = byNode[nodeId]; row; row = byNode[row.parent_node_id]) path.unshift(row);
	return path;
}

const nextId = (rows, field) => Math.max(0, ...rows.map((row) => num(row[field]))) + 1;

export function setPartStages(doc) {
	for (const part of doc.items) {
		const stages = stagesOf(doc.operations, num(part.parent_node_id));
		const ids = stages.map((stage) => num(stage.operation_id));
		if (!ids.includes(num(part.operation_id))) part.operation_id = ids[0] || 0;
	}
}

export function addStage(doc, nodeId, values = {}) {
	doc.operations.push({
		operation_id: nextId(doc.operations, "operation_id"),
		bom_node_id: nodeId,
		operation: "",
		workstation_type: "",
		time_in_mins: 30,
		output_item: "",
		output_quantity: 1,
		is_subcontracted: 0,
		service_item: "",
		...values,
	});
	setPartStages(doc);
}

export function addRoutingStages(doc, nodeId, routingOperations) {
	const ordered = [...routingOperations].sort(
		(a, b) => num(a.sequence_id) - num(b.sequence_id) || num(a.idx) - num(b.idx)
	);
	for (const row of ordered) {
		addStage(doc, nodeId, {
			operation: row.operation,
			workstation_type: row.workstation_type || "",
			workstation: row.workstation || "",
			time_in_mins: num(row.time_in_mins),
			is_subcontracted: num(row.is_subcontracted),
		});
	}
}

export function removeStage(doc, stage) {
	doc.operations.splice(doc.operations.indexOf(stage), 1);
	setPartStages(doc);
}

export function moveStage(doc, stage, offset) {
	const stages = stagesOf(doc.operations, num(stage.bom_node_id));
	const other = stages[stages.indexOf(stage) + offset];
	if (!other) return;

	const from = doc.operations.indexOf(stage);
	const to = doc.operations.indexOf(other);
	[doc.operations[from], doc.operations[to]] = [other, stage];
}

export function addPart(doc, nodeId, item, operationId) {
	doc.items.push({
		node_id: nextId(doc.items, "node_id"),
		parent_node_id: nodeId,
		part_number: item.item_code,
		part_name: item.item_name || item.item_code,
		item_code: item.item_code,
		item_name: item.item_name,
		uom: item.stock_uom,
		qty: 1,
		source: "Manual",
		operation_id: operationId || 0,
	});
	setPartStages(doc);
}

export function removePart(doc, part) {
	if (part.source !== "Manual") {
		part.exclude_from_bom = 1;
		return;
	}

	childrenOf(doc.items, part.node_id).forEach((child) => removePart(doc, child));
	stagesOf(doc.operations, part.node_id).forEach((stage) => removeStage(doc, stage));
	const secondaryItems = doc.secondary_items || [];
	for (const row of secondaryItems.filter((row) => num(row.bom_node_id) === part.node_id)) {
		secondaryItems.splice(secondaryItems.indexOf(row), 1);
	}
	doc.items.splice(doc.items.indexOf(part), 1);
}
