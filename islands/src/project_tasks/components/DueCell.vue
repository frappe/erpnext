<script setup>
import { computed } from "vue";
import { days_until, long_date, short_date } from "../lib/dates.js";

const props = defineProps({
	date: { type: String, default: null },
	// hint only for open work
	open: { type: Boolean, default: false },
});

const __ = window.__;

// "Today" / "In N days", in the title
const hint = computed(() => {
	if (!props.date || !props.open) return null;
	const days = days_until(props.date);
	if (days === 0) return __("Today");
	if (days === 1) return __("In 1 day");
	if (days > 1 && days <= 7) return __("In {0} days", [days]);
	return null;
});
</script>

<template>
	<!-- native title: cheaper than a tooltip per date in a long list -->
	<span
		v-if="date"
		class="relative truncate text-base tabular-nums text-ink-gray-7"
		:title="hint ? `${long_date(date)} · ${hint}` : long_date(date)"
	>
		{{ short_date(date) }}
	</span>
</template>
