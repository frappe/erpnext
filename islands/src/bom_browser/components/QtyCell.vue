<script setup>
import { useFormat } from "../format.js";

// A quantity in its own UOM, with the stock UOM equivalent underneath when the two differ.
defineProps({
	qty: { type: Number, default: 0 },
	uom: { type: String, default: "" },
	stockQty: { type: Number, default: 0 },
	stockUom: { type: String, default: "" },
	note: { type: String, default: "" },
});

const __ = window.__;
const format = useFormat();
</script>

<template>
	<div class="w-full min-w-0 text-right">
		<div class="truncate text-base tabular-nums text-ink-gray-8">{{ format.qty(qty) }} {{ __(uom) }}</div>
		<div v-if="uom !== stockUom" class="truncate text-xs tabular-nums text-ink-gray-5">
			= {{ format.qty(stockQty) }} {{ __(stockUom) }}
		</div>
		<div v-else-if="note" class="truncate text-xs text-ink-gray-5">{{ note }}</div>
	</div>
</template>
