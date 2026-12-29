import { MATERIAL_TONES, toneFor } from "./machines";
import { __ } from "./api";
import { num } from "./format";

export const machineModelOf = (stage, machines) =>
	machines[stage.workstation]?.machine_model || stage.machine_model;

export const madeItems = (doc) =>
	new Set(
		[doc.production_item, ...(doc.stages || []).map((stage) => stage.semi_finished_good)].filter(Boolean)
	);

export function toScenePlant(doc, machines, item) {
	const made = madeItems(doc);
	const isBought = (row) => !made.has(row.item_code);
	const stages = (doc.stages || []).map((s, i) => ({
		id: s.name || `stage-${i}`,
		machine_model: machineModelOf(s, machines),
		shapes: machines[s.workstation]?.shapes || [],
		name: s.operation || s.stage_name,
		output: s.semi_finished_good || "",
		packaging: (doc.packing_materials || []).filter(isBought).map((p) => p.item_name || p.item_code),
		sequence: num(s.sequence_id),
	}));
	return {
		id: doc.name || "new",
		name: doc.name || "",
		product: {
			name: item?.item_name || doc.production_item || "",
			unit: item?.stock_uom || __("Unit"),
			fillKg: num(item?.weight_per_unit),
			color: toneFor(doc.production_item),
		},
		materials: (doc.materials || [])
			.map((m, i) => ({
				id: m.item_code || `material-${i}`,
				name: m.item_name || m.item_code || "",
				pct: num(m.percentage),
				balance: !!m.is_balance_item,
				storage: m.storage,
				stage: num(m.stage_row_id) || 1,
				color: MATERIAL_TONES[i % MATERIAL_TONES.length],
			}))
			.filter((m, i) => isBought(doc.materials[i])),
		stages,
	};
}

export const READ_ONLY = Symbol("readOnly");
export const EXPANDED_PARTS = Symbol("expandedParts");
export const SKIPS_SEMI_FINISHED_GOODS = Symbol("skipsSemiFinishedGoods");
