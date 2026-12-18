<script setup>
import PartRows from "./PartRows.vue";
import { __ } from "../../lib/api";
import { fmt, num } from "../../lib/format";

defineProps({
	doc: Object,
	stage: Object,
	index: Number,
	parts: Array,
	stageOptions: Array,
	makesItem: Boolean,
	skipsSemiFinishedGoods: Boolean,
	host: Object,
	currency: String,
	finishedGood: String,
});
</script>

<template>
	<div class="rounded-5 border border-outline-gray-2 bg-surface-base">
		<div class="flex h-12 items-center gap-2 border-b border-outline-gray-1 px-3">
			<span
				class="flex size-6 shrink-0 items-center justify-center rounded-full border border-outline-gray-3 text-xs tabular-nums text-ink-gray-6"
			>
				{{ index + 1 }}
			</span>
			<p class="min-w-0 truncate text-base font-medium text-ink-gray-8">
				{{ stage.operation || __("New Operation") }}
			</p>
			<p class="min-w-0 flex-1 truncate text-sm text-ink-gray-5">
				{{ stage.workstation || stage.workstation_type || __("No workstation") }}
			</p>
			<p v-if="stage.is_subcontracted" class="shrink-0 text-sm text-ink-gray-6">
				{{ __("Subcontracted") }}
			</p>
			<p class="shrink-0 text-sm tabular-nums text-ink-gray-6">
				{{ __("{0} min", [fmt(num(stage.time_in_mins))]) }}
			</p>
		</div>
		<div class="p-3">
			<PartRows
				:doc="doc"
				:parts="parts"
				:node-id="num(stage.bom_node_id)"
				:operation-id="num(stage.operation_id)"
				:stage-options="stageOptions"
				with-operations
				:host="host"
				:currency="currency"
				:finished-good="finishedGood"
				:skips-semi-finished-goods="skipsSemiFinishedGoods"
			/>
		</div>
		<div class="flex h-12 items-center gap-2 border-t border-outline-gray-1 bg-surface-gray-1 px-3">
			<span class="lucide-arrow-right size-4 shrink-0 text-ink-gray-6" aria-hidden="true" />
			<p
				v-if="makesItem && stage.output_item"
				class="min-w-0 flex-1 truncate text-sm font-medium text-ink-gray-8"
			>
				{{ stage.output_item }}
			</p>
			<p v-else class="min-w-0 flex-1 truncate text-sm text-ink-gray-6">
				{{ __("Passes to the next operation") }}
			</p>
		</div>
	</div>
</template>
