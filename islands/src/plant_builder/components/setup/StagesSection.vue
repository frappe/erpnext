<script setup>
import { computed } from "vue";
import StageCard from "./StageCard.vue";
import { __ } from "../../lib/api";
import { isPackingModel } from "../../lib/machines";
import { machineModelOf } from "../../lib/plant";

const props = defineProps({
	doc: Object,
	machines: Object,
	outputs: { type: Object, default: () => ({}) },
	data: { type: Object, default: () => ({}) },
});

const models = computed(() => props.doc.stages.map((stage) => machineModelOf(stage, props.machines)));
const items = computed(() => props.data.items || {});
const groups = computed(() =>
	props.doc.stages.reduce((groups, stage, index) => {
		const last = groups.at(-1);
		if (last && last[0].stage.sequence_id === stage.sequence_id) last.push({ stage, index });
		else groups.push([{ stage, index }]);
		return groups;
	}, [])
);
</script>

<template>
	<section class="space-y-3">
		<h2 class="text-lg-semibold text-ink-gray-8">{{ __("Formula") }}</h2>
		<div
			v-for="group in groups"
			:key="group[0].stage.operation_id || group[0].index"
			:class="group.length > 1 && 'space-y-2 rounded-5 border border-dashed border-outline-gray-3 p-2'"
		>
			<p v-if="group.length > 1" class="flex items-center gap-1.5 px-1 text-sm text-ink-gray-6">
				<span class="lucide-split size-4 shrink-0 rotate-90" aria-hidden="true" />
				{{
					__(
						"These operations run at the same time. The next operation starts when all of them finish."
					)
				}}
			</p>
			<div class="grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(min(100%,30rem),1fr))]">
				<StageCard
					v-for="{ stage, index } in group"
					:key="stage.operation_id || index"
					:doc="doc"
					:stage="stage"
					:index="index"
					:machine-model="models[index]"
					:output="outputs[stage.operation_id]"
					:output-uom="items[stage.semi_finished_good]?.stock_uom"
					:data="data"
					:packing-index="models.findIndex(isPackingModel)"
				/>
			</div>
		</div>
		<p v-if="!doc.stages.length" class="text-p-sm text-ink-gray-5">
			{{ __("Add the operations in the Operations table above. Their materials show here.") }}
		</p>
	</section>
</template>
