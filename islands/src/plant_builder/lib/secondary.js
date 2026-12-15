import { num } from "./format";

export const COMPONENT_COST = "% of Component Cost";

export const SECONDARY_FIELDS = [
	"name",
	"bom_node_id",
	"secondary_item_type",
	"item_code",
	"qty",
	"uom",
	"valuation_type",
	"cost_allocation_per",
	"cost",
	"process_loss_per",
];

export function addSecondaryItem(rows, nodeId) {
	rows.push({
		bom_node_id: nodeId,
		secondary_item_type: "By-Product",
		item_code: "",
		qty: 1,
		uom: "",
		valuation_type: "Valuation Rate",
		cost_allocation_per: 0,
		cost: 0,
		process_loss_per: 0,
	});
}

export function removeSecondaryItem(rows, row) {
	rows.splice(rows.indexOf(row), 1);
}

export const scaleSecondaryItems = (rows, factor) =>
	rows.map((row) => ({ ...row, qty: num(row.qty) * factor, cost: num(row.cost) * factor }));
