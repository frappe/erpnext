<script setup>
import { PRIORITY_ICONS } from "../lib/tasks.js";

defineProps({
	priority: { type: String, default: "" },
});

// desk puts this sprite in the page, out of the island's reach; the same URL is served from cache
const SPRITE = `/assets/frappe/icons/lucide/icons.svg?v=${window._version_number}`;
</script>

<template>
	<svg
		viewBox="0 0 24 24"
		fill="none"
		stroke="currentColor"
		stroke-width="1.5"
		stroke-linecap="round"
		stroke-linejoin="round"
		aria-hidden="true"
	>
		<use :href="`${SPRITE}#icon-${PRIORITY_ICONS[priority] || 'signal'}`" />
	</svg>
</template>
