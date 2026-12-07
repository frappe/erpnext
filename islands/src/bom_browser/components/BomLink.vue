<script setup>
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { Combobox, debounce } from "frappe-ui";

import { useBomSearch } from "../api.js";

// A Link field for BOM. Not framework's Link, which posts its search without the CSRF token.
const model = defineModel({ type: String, default: "" });

const __ = window.__;
const open = ref(false);
const txt = ref("");
const search = useBomSearch(() => txt.value);

function find(value) {
	txt.value = value;
	search.fetch();
}
const find_later = debounce((value) => find(value.trim()), 300);

// The picked BOM stays an option, so the field can still show it after a search that misses it.
const options = computed(() => {
	const rows = (search.data || []).map((row) => ({
		label: row.value,
		value: row.value,
		description: row.description,
	}));
	if (model.value && !rows.some((row) => row.value === model.value)) {
		rows.unshift({ label: model.value, value: model.value });
	}
	return rows;
});

watch(open, (is_open) => {
	find_later.cancel();
	if (is_open) find("");
});
onBeforeUnmount(() => find_later.cancel());
</script>

<template>
	<Combobox
		v-model="model"
		v-model:open="open"
		:options="options"
		:filterable="false"
		:loading="search.loading && !search.data"
		:placeholder="__('Select BOM')"
		:aria-label="__('BOM')"
		:empty-text="__('No submitted BOM found')"
		open-on-focus
		@input="find_later($event.target.value)"
	/>
</template>
