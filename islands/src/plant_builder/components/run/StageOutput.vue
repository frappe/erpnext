<script setup>
import { computed, inject, ref } from "vue";
import { Button, TextInput } from "frappe-ui";
import { __ } from "../../lib/api";
import { fmt, num, plural, round } from "../../lib/format";

const props = defineProps({ stage: Object, meta: Object });
const run = inject("run");
const local = run.local;
const plan = computed(() => run.state.value.plan);
const idx = computed(() => props.stage.idx);
const plannedQty = computed(() => num(props.stage.output.planned_qty));
const pendingQty = computed(() => num(local.pendingQty[idx.value]));
const lossQty = computed(() => num(local.lossQty[idx.value]));
const notice = ref("");
const restAfter = (...quantities) =>
	round(plannedQty.value - quantities.reduce((sum, qty) => sum + num(qty), 0), 3);
const withUom = (qty) => `${fmt(qty)} ${props.stage.output.uom || ""}`;

const doneModel = computed({
	get: () => local.output[idx.value],
	set: (value) => {
		if (num(value) === num(local.output[idx.value])) return;
		notice.value = "";
		const pending = restAfter(value, lossQty.value);
		if (pending < 0) {
			value = restAfter(lossQty.value);
			notice.value = __("Quantity Done cannot be greater than {0}", [withUom(value)]);
		}
		local.output[idx.value] = value;
		local.pendingQty[idx.value] = Math.max(pending, 0);
	},
});
const pendingModel = computed({
	get: () => local.pendingQty[idx.value],
	set: (value) => {
		if (num(value) === num(local.pendingQty[idx.value])) return;
		notice.value = "";
		const loss = restAfter(local.output[idx.value], value);
		if (loss < 0) {
			notice.value = __("Pending cannot be greater than {0}", [
				withUom(restAfter(local.output[idx.value])),
			]);
			value = 0;
		}
		local.pendingQty[idx.value] = value;
		local.lossQty[idx.value] = restAfter(local.output[idx.value], value);
	},
});
const lossModel = computed({
	get: () => local.lossQty[idx.value],
	set: (value) => {
		if (num(value) === num(local.lossQty[idx.value])) return;
		notice.value = "";
		const pending = restAfter(local.output[idx.value], value);
		if (pending < 0) {
			notice.value = __("Process Loss cannot be greater than {0}", [
				withUom(restAfter(local.output[idx.value])),
			]);
			value = 0;
		}
		local.lossQty[idx.value] = value;
		local.pendingQty[idx.value] = restAfter(local.output[idx.value], value);
	},
});
const doneShare = computed(() =>
	plannedQty.value ? (plannedQty.value - pendingQty.value) / plannedQty.value : 1
);

const consumedWeight = computed(() =>
	props.stage.items
		.filter((row) => row.weight_factor)
		.reduce((sum, row) => sum + num(row.transferred_qty) / row.weight_factor, 0)
);
const packingSets = computed(() => {
	const perUnit = Object.fromEntries(
		(run.state.value.plant.doc.packing_materials || []).map((row) => [
			row.item_code,
			num(row.qty_per_unit),
		])
	);
	const sets = props.stage.items
		.filter((row) => perUnit[row.item_code])
		.map((row) => num(row.transferred_qty) / perUnit[row.item_code]);
	return sets.length ? Math.min(...sets) : Infinity;
});
const outputWeight = computed(() => {
	const factor = num(props.stage.output.weight_factor);
	return factor ? num(local.output[props.stage.idx]) / factor : null;
});
const unit = computed(() => plural(props.stage.output.uom || ""));
const outputLabel = computed(() => {
	const output = props.stage.output;
	if (props.meta.pack) return __("Good {0}", [unit.value.toLowerCase()]);
	if (output.carries_cost) return __("Quantity Done ({0})", [output.uom]);
	return __("{0} Made ({1})", [output.item_name, output.uom]);
});

const errors = computed(() => {
	const output = num(local.output[idx.value]);
	if (output <= 0) return [__("Enter the quantity made")];
	if (num(lossQty.value) < 0 || pendingQty.value < 0) return [__("Quantities cannot be negative")];
	const units = output + num(lossQty.value) + pendingQty.value;
	if (props.meta.pack && units > packingSets.value + 0.001) {
		return [
			__("Only {0} sets of packing material were issued to the line", [fmt(round(packingSets.value))]),
		];
	}
	if (Math.abs(units - plannedQty.value) > 0.001) {
		return [
			__("Done, Process Loss and Pending must add up to the lot quantity of {0} {1}", [
				fmt(plannedQty.value),
				props.stage.output.uom,
			]),
		];
	}
	return qualityErrors();
});

function qualityErrors() {
	const quality = props.stage.quality;
	if (!quality) return [];
	return quality.parameters
		.filter((p) => p.numeric)
		.map((p) => {
			const value = local.readings[props.stage.idx]?.[p.specification];
			if (value === "" || value == null) return __("Enter the {0} reading", [p.specification]);
			if (num(value) < num(p.min_value) || num(value) > num(p.max_value)) {
				return __("{0} is outside {1} to {2}. Adjust the batch and test again.", [
					p.specification,
					fmt(p.min_value),
					fmt(p.max_value),
				]);
			}
		})
		.filter(Boolean);
}

const carriesEarlierWork = computed(() => {
	const stages = run.state.value.stages;
	return (
		stages.some((stage) => stage.output.carries_cost) &&
		stages.some((stage) => stage.sequence_id < props.stage.sequence_id)
	);
});

const facts = computed(() => {
	const output = num(local.output[idx.value]);
	if (props.meta.pack) {
		const filled = (output + num(lossQty.value)) * plan.value.weight_per_unit;
		const filledInto = [
			__("Filled into {0}", [unit.value.toLowerCase()]),
			`${fmt(round(filled))} ${plan.value.weight_uom}`,
		];
		if (carriesEarlierWork.value) return [filledInto];
		return [
			filledInto,
			[__("Left in the line"), `${fmt(round(consumedWeight.value - filled))} ${plan.value.weight_uom}`],
		];
	}
	const weightIn = consumedWeight.value * doneShare.value;
	const wentIn = [__("Went in"), `${fmt(round(weightIn))} ${plan.value.weight_uom}`];
	if (outputWeight.value === null || carriesEarlierWork.value) return [wentIn];
	const yieldPercentage = weightIn ? round((outputWeight.value / weightIn) * 100, 1) : 0;
	return [
		wentIn,
		...(props.stage.output.uom !== plan.value.weight_uom
			? [
					[
						props.stage.output.carries_cost ? __("Done") : __("Made"),
						`${fmt(round(outputWeight.value))} ${plan.value.weight_uom}`,
					],
			  ]
			: []),
		[
			__("Lost in this operation"),
			`${fmt(round(weightIn - outputWeight.value))} ${plan.value.weight_uom}`,
		],
		[__("Yield"), `${fmt(yieldPercentage)}%`],
	];
});
</script>

<template>
	<div class="space-y-4">
		<div class="space-y-4">
			<TextInput v-model="doneModel" type="number" :label="outputLabel" />
			<div class="grid grid-cols-2 gap-3">
				<TextInput v-model="lossModel" type="number" :label="__('Process Loss')" />
				<TextInput
					v-model="pendingModel"
					type="number"
					:label="__('Pending')"
					:description="__('Finished in a new lot')"
				/>
			</div>
			<template v-if="stage.quality">
				<TextInput
					v-for="parameter in stage.quality.parameters.filter((p) => p.numeric)"
					:key="parameter.specification"
					v-model="local.readings[stage.idx][parameter.specification]"
					type="number"
					:label="__('{0} Reading', [parameter.specification])"
					:description="
						__('Target is {0} to {1}', [fmt(parameter.min_value), fmt(parameter.max_value)])
					"
				/>
			</template>
		</div>
		<div class="space-y-1.5 rounded-4 bg-surface-gray-1 p-3">
			<div
				v-for="[label, value] in facts"
				:key="label"
				class="flex items-center justify-between gap-3 text-sm"
			>
				<span class="truncate text-ink-gray-6">{{ label }}</span>
				<span class="shrink-0 tabular-nums text-ink-gray-8">{{ value }}</span>
			</div>
		</div>
		<p v-if="notice" class="text-p-sm text-ink-amber-5">{{ notice }}</p>
		<p v-for="error in errors" :key="error" class="text-p-sm text-ink-red-5">{{ error }}</p>
		<Button
			variant="solid"
			icon-left="lucide-package-check"
			class="w-full"
			:label="meta.action"
			:loading="run.busy.value"
			:disabled="errors.length > 0 || run.paused.value"
			@click="run.produce(stage)"
		/>
	</div>
</template>
