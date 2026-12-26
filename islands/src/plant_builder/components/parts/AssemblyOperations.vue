<script setup>
import { computed, inject, ref } from "vue";
import { Button } from "frappe-ui";
import ParallelGroups from "../ParallelGroups.vue";
import PartStageCard from "./PartStageCard.vue";
import { __ } from "../../lib/api";
import { num } from "../../lib/format";
import { READ_ONLY } from "../../lib/plant";
import { childrenOf, stagesOf } from "../../lib/parts";

const props = defineProps({
	doc: Object,
	nodeId: Number,
	skipsSemiFinishedGoods: Boolean,
	host: Object,
	currency: String,
	finishedGood: String,
});
const readOnly = inject(READ_ONLY, ref(false));

const stages = computed(() => stagesOf(props.doc.operations, props.nodeId));
const stageOptions = computed(() =>
	stages.value.map((stage, i) => ({
		label: `${i + 1}. ${stage.operation || __("New Operation")}`,
		operationId: num(stage.operation_id),
	}))
);
const partsOf = (stage) =>
	childrenOf(props.doc.items, props.nodeId).filter(
		(part) => num(part.operation_id) === num(stage.operation_id)
	);
</script>

<template>
	<div class="space-y-3">
		<ParallelGroups v-slot="{ stage, index }" :stages="stages" stacked>
			<PartStageCard
				:doc="doc"
				:stage="stage"
				:index="index"
				:parts="partsOf(stage)"
				:stage-options="stageOptions"
				:makes-item="!skipsSemiFinishedGoods || index === stages.length - 1"
				:host="host"
				:currency="currency"
				:finished-good="finishedGood"
				:skips-semi-finished-goods="skipsSemiFinishedGoods"
			/>
		</ParallelGroups>
		<div v-if="!readOnly" class="flex gap-2">
			<Button icon-left="lucide-plus" :label="__('Add Operation')" @click="host.addOperation(nodeId)" />
			<Button icon-left="lucide-route" :label="__('Add Routing')" @click="host.addRouting(nodeId)" />
		</div>
	</div>
</template>
