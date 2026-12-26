<script setup>
import { computed, watch } from "vue";
import { Link } from "@framework/ui";
import { useHost } from "@framework/ui/island";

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
	host.navigate?.(name ? route_to("bom-browser", name) : "bom-browser");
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
			name ? [{ label: __("Open BOM"), onClick: () => host.navigate?.(route_to("bom", name)) }] : []
		);
	},
	{ immediate: true }
);
</script>

<template>
	<div class="flex h-full flex-col bg-surface-base text-ink-gray-9">
		<div class="flex items-center border-b border-outline-gray-1 px-3 py-2 sm:px-5">
			<Link
				class="w-80"
				doctype="BOM"
				:filters="{ docstatus: 1 }"
				:placeholder="__('Select BOM')"
				:model-value="bom || null"
				@update:model-value="browse"
			/>
		</div>

		<div class="min-h-0 flex-1">
			<BomView v-if="bom" :key="bom" :bom="bom" @browse="browse" @loaded="loaded" />
			<div v-else class="flex flex-col items-center gap-2 py-16 text-center">
				<span class="lucide-network size-6 text-ink-gray-4" aria-hidden="true" />
				<p class="text-base text-ink-gray-7">{{ __("Select a BOM to see every level of it") }}</p>
			</div>
		</div>
	</div>
</template>
