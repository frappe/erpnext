<script setup>
import { computed, watch } from "vue";
import { useHost } from "@framework/ui/island";

import BomList from "./BomList.vue";
import BomView from "./BomView.vue";

// A desk page island: `route` is the URL below the page, such as ["BOM-0001"].
const props = defineProps({
	route: { type: Array, default: () => [] },
	query: { type: Object, default: () => ({}) },
});
const emit = defineEmits(["title", "actions"]);

const __ = window.__;
const host = useHost();
const bom = computed(() => props.route[0] || props.query.bom || "");
const route_to = (...parts) => parts.map((part) => encodeURIComponent(part)).join("/");

function browse(name) {
	host.navigate?.(route_to("bom-browser", name));
}

// The title is the name the server returned, never the URL, so a crafted link cannot set it.
function loaded(doc) {
	emit("title", doc.name);
}

watch(
	bom,
	(name) => {
		emit("title", __("BOM Browser"));
		emit(
			"actions",
			name
				? [
						{ label: __("Open BOM"), onClick: () => host.navigate?.(route_to("bom", name)) },
						{ label: __("All BOMs"), onClick: () => host.navigate?.("bom-browser") },
				  ]
				: []
		);
	},
	{ immediate: true }
);
</script>

<template>
	<div class="h-full bg-surface-base text-ink-gray-9">
		<BomView v-if="bom" :key="bom" :bom="bom" @browse="browse" @loaded="loaded" />
		<BomList v-else @browse="browse" />
	</div>
</template>
