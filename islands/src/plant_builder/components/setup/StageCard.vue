<script setup>
import { computed } from "vue";
import StageMaterials from "./StageMaterials.vue";
import { __ } from "../../lib/api";
import { fmt, num } from "../../lib/format";
import { isPackingModel, machineOf } from "../../lib/machines";

const props = defineProps({
	doc: Object,
	stage: Object,
	index: Number,
	machineModel: String,
	output: Number,
	outputUom: String,
	data: { type: Object, default: () => ({}) },
	packingIndex: { type: Number, default: -1 },
});

const machine = computed(() => machineOf(props.machineModel));
const isPacking = computed(() => isPackingModel(props.machineModel));
const items = computed(() => props.data.items || {});
const finishedGood = computed(() => props.data.item || {});
const loss = computed(() => num(props.data.weight_losses?.[props.stage.operation_id]));
const outputName = computed(() => {
	const item = props.stage.semi_finished_good;
	return item ? items.value[item]?.item_name || item : __("Passes to the next operation");
});
const stageLabel = (stage, i) => {
	const machine = machineOf(stage.machine_model);
	return `${i + 1}. ${stage.operation || __(machine.stage || machine.label)}`;
};
const moveOptions = computed(() =>
	props.doc.stages
		.map((stage, i) => ({ label: stageLabel(stage, i), stageNo: i + 1 }))
		.filter((_, i) => i !== props.index)
);
</script>

<template>
	<div class="rounded-5 border border-outline-gray-2 bg-surface-base">
		<div class="flex h-12 items-center gap-2 border-b border-outline-gray-1 px-3">
			<span
				class="flex size-6 shrink-0 items-center justify-center rounded-full border border-outline-gray-3 text-xs tabular-nums text-ink-gray-6"
			>
				{{ index + 1 }}
			</span>
			<span class="size-4 shrink-0 text-ink-gray-6" :class="machine.icon" aria-hidden="true" />
			<p class="min-w-0 truncate text-base font-medium text-ink-gray-8">
				{{ stage.operation || __(machine.stage || machine.label) }}
			</p>
			<p class="min-w-0 flex-1 truncate text-sm text-ink-gray-5">
				{{ stage.workstation || __("No workstation") }}
			</p>
			<p v-if="!isPacking" class="shrink-0 text-sm tabular-nums text-ink-gray-6">
				{{ __("Yield {0}%", [fmt(num(stage.yield_percentage))]) }}
			</p>
		</div>
		<div class="p-3">
			<StageMaterials
				:doc="doc"
				:data="data"
				:stage-no="index + 1"
				:packing-no="packingIndex + 1"
				:stage-options="moveOptions"
			/>
		</div>
		<div
			v-if="!isPacking"
			class="flex min-h-12 items-center gap-2 border-t border-outline-gray-1 bg-surface-gray-1 px-3 py-2"
		>
			<span class="lucide-arrow-right size-4 shrink-0 text-ink-gray-6" aria-hidden="true" />
			<div class="min-w-0 flex-1">
				<p class="truncate text-sm font-medium text-ink-gray-8">{{ outputName }}</p>
				<p v-if="loss" class="truncate text-xs text-ink-gray-5">
					{{ __("Loses {0} {1} to the yield", [fmt(loss), finishedGood.weight_uom || ""]) }}
				</p>
			</div>
			<p v-if="output" class="shrink-0 text-sm font-medium tabular-nums text-ink-gray-8">
				{{ fmt(output) }} {{ outputUom || "" }}
			</p>
		</div>
		<div
			v-else-if="doc.production_item"
			class="flex h-12 items-center gap-2 border-t border-outline-gray-1 bg-surface-gray-1 px-3"
		>
			<span class="lucide-package-check size-4 shrink-0 text-ink-gray-6" aria-hidden="true" />
			<p class="min-w-0 flex-1 truncate text-sm font-medium text-ink-gray-8">
				{{ finishedGood.item_name || doc.production_item }}
			</p>
			<p class="shrink-0 text-sm font-medium tabular-nums text-ink-gray-8">
				{{ fmt(num(doc.batch_size)) }} {{ finishedGood.stock_uom || "" }}
			</p>
		</div>
	</div>
</template>
