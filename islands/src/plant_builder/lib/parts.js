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
}

export function removePart(doc, part) {
	if (part.source !== "Manual") {
		part.exclude_from_bom = 1;
		return;
	}

	childrenOf(doc.items, part.node_id).forEach((child) => removePart(doc, child));
	doc.items.splice(doc.items.indexOf(part), 1);
}
