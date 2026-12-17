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
</script>

<template>
	<section class="space-y-3">
		<h2 class="text-lg-semibold text-ink-gray-8">{{ __("Formula") }}</h2>
		<StageCard
			v-for="(stage, i) in doc.stages"
			:key="stage.operation_id || i"
			:doc="doc"
			:stage="stage"
			:index="i"
			:machine-model="models[i]"
			:output="outputs[stage.operation_id]"
			:output-uom="items[stage.semi_finished_good]?.stock_uom"
			:data="data"
			:packing-index="models.findIndex(isPackingModel)"
		/>
		<p v-if="!doc.stages.length" class="text-p-sm text-ink-gray-5">
			{{ __("Add the operations in the Operations table above. Their materials show here.") }}
		</p>
	</section>
</template>
