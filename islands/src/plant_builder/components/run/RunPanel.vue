<script setup>
import { computed, inject, ref, watch } from "vue";
import { Alert, ScrollArea } from "frappe-ui";
import PlanStep from "./PlanStep.vue";
import StageStep from "./StageStep.vue";
import DoneSummary from "./DoneSummary.vue";
import EntryLog from "./EntryLog.vue";
import { __ } from "../../lib/api";

const run = inject("run");
const list = ref(null);
const stages = computed(() => run.stages.value.map((stage, index) => ({ stage, index })));
const activeStages = computed(() => stages.value.filter((row) => run.isActive(row.stage)));
const otherStages = computed(() => stages.value.filter((row) => !run.isActive(row.stage)));
const running = computed(() => activeStages.value.map((row) => row.stage.idx).join());

watch(
	running,
	(value) => {
		if (!value) return;
		list.value?.closest("[data-reka-scroll-area-viewport]")?.scrollTo({ top: 0, behavior: "smooth" });
	},
	{ flush: "post" }
);
</script>

<template>
	<aside class="flex min-h-0 flex-col bg-surface-base">
		<ScrollArea class="min-h-0 flex-1" viewport-class="px-4 pt-4 pb-10">
			<Alert
				v-if="run.paused.value"
				class="mb-4"
				theme="amber"
				:title="__('Work Order is on hold')"
				:description="
					__('The timer and the machines are stopped. Resume to carry on from where you left off.')
				"
			/>
			<DoneSummary v-if="run.status.value === 'Completed'" class="mb-4" />
			<div ref="list" class="divide-y divide-outline-gray-1 rounded-5 border border-outline-gray-2">
				<StageStep
					v-for="row in activeStages"
					:key="row.stage.idx"
					:stage="row.stage"
					:index="row.index"
				/>
				<PlanStep />
				<StageStep
					v-for="row in otherStages"
					:key="row.stage.idx"
					:stage="row.stage"
					:index="row.index"
				/>
			</div>
			<EntryLog class="mt-6" />
		</ScrollArea>
	</aside>
</template>
