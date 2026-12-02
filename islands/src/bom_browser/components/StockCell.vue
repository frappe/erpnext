<script setup>
import { useFormat } from "../format.js";

// The actual stock only. Shortages show in the side panel and on the Exploded Materials tab.
defineProps({ node: { type: Object, required: true } });

const __ = window.__;
const format = useFormat();
</script>

<template>
	<div class="w-full text-right">
		<div v-if="node.kind === 'phantom'" class="text-base text-ink-gray-4">—</div>
		<div v-else class="text-base tabular-nums text-ink-gray-7">
			{{ format.qty(node.actual_qty) }} {{ __(node.stock_uom) }}
		</div>
	</div>
</template>
