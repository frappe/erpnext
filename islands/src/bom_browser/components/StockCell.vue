<script setup>
import { computed } from "vue";

import { useFormat } from "../format.js";
import { shortage } from "../tree.js";

const props = defineProps({ node: { type: Object, required: true } });

const __ = window.__;
const format = useFormat();
const short = computed(() => shortage(props.node));
// A raw material that is short stops the run. A sub-assembly that is short is made in it.
const made = computed(() => props.node.kind !== "raw");
</script>

<template>
	<div class="w-full text-right">
		<template v-if="node.kind === 'phantom'">
			<div class="text-base text-ink-gray-4">—</div>
			<div class="text-xs text-ink-gray-5">{{ __("Exploded") }}</div>
		</template>
		<template v-else>
			<div class="text-base tabular-nums text-ink-gray-7">{{ format.qty(node.actual_qty) }}</div>
			<!-- Gray for both: only a raw material that is short blocks the run, so only it gets the red dot -->
			<div
				class="flex items-center justify-end gap-1 truncate text-xs tabular-nums"
				:class="short === 0 ? 'text-ink-green-5' : 'text-ink-gray-5'"
			>
				<span
					v-if="short > 0 && !made"
					class="size-1.5 shrink-0 rounded-full bg-surface-red-7"
					aria-hidden="true"
				/>
				<template v-if="short === 0">{{ __("Available") }}</template>
				<template v-else-if="made">{{ __("To make {0}", [format.qty(short)]) }}</template>
				<template v-else>{{ __("Short {0}", [format.qty(short)]) }}</template>
			</div>
		</template>
	</div>
</template>
