<script setup>
import { ref, watch } from "vue";
import { Badge, TextInput, debounce } from "frappe-ui";
import { List, ListCell, ListHeader, ListHeaderCell, ListRow, ListRows } from "frappe-ui/list";
import { useHost } from "@framework/ui/island";

import { useBoms } from "./api.js";

// The page with no BOM in its route: pick one to browse.
const emit = defineEmits(["browse"]);

const __ = window.__;
const host = useHost();
const query = ref("");
const txt = ref("");
watch(
	query,
	debounce((value) => (txt.value = value.trim()), 300)
);
const call = useBoms(() => txt.value);

const status = (bom) => {
	if (!bom.is_active) return { label: __("Inactive"), theme: "gray" };
	if (bom.is_default) return { label: __("Default"), theme: "green" };
	return { label: __("Active"), theme: "blue" };
};
const quantity = (bom) =>
	host.format ? host.format(bom.quantity, { fieldtype: "Float" }) : String(bom.quantity);
</script>

<template>
	<div class="px-3 pb-10 pt-5 sm:px-5">
		<div class="mb-4 flex items-center gap-2">
			<p class="text-sm text-ink-gray-5">{{ __("Pick a BOM to see every level of it.") }}</p>
			<TextInput
				v-model="query"
				class="ml-auto w-64"
				:placeholder="__('Search BOM or item')"
				:aria-label="__('Search BOMs')"
			>
				<template #prefix>
					<span class="lucide-search size-4 text-ink-gray-5" aria-hidden="true" />
				</template>
			</TextInput>
		</div>

		<p v-if="call.error" role="alert" class="text-sm text-ink-red-7">{{ __("Could not load BOMs") }}</p>
		<List v-else :columns="['minmax(14rem,1fr)', '13rem', '7rem']" :row-height="52">
			<ListHeader>
				<ListHeaderCell>{{ __("Item") }}</ListHeaderCell>
				<ListHeaderCell>{{ __("BOM") }}</ListHeaderCell>
				<ListHeaderCell>{{ __("Status") }}</ListHeaderCell>
			</ListHeader>
			<ListRows :items="call.data || []" v-slot="{ item }">
				<ListRow class="cursor-pointer" @click="emit('browse', item.name)">
					<ListCell>
						<div class="min-w-0">
							<div class="truncate text-base text-ink-gray-8">
								{{ item.item_name || item.item }}
							</div>
							<div class="truncate text-xs text-ink-gray-5">
								{{ item.item }} · {{ __("makes {0} {1}", [quantity(item), __(item.uom)]) }}
							</div>
						</div>
					</ListCell>
					<ListCell>
						<span class="truncate text-sm tabular-nums text-ink-gray-7">{{ item.name }}</span>
					</ListCell>
					<ListCell>
						<Badge :label="status(item).label" :theme="status(item).theme" variant="subtle" />
					</ListCell>
				</ListRow>
			</ListRows>
		</List>

		<div
			v-if="!call.loading && !call.error && !(call.data || []).length"
			class="flex flex-col items-center gap-2 py-16 text-center"
		>
			<span class="lucide-network size-6 text-ink-gray-4" aria-hidden="true" />
			<p class="text-base text-ink-gray-7">{{ __("No submitted BOM found") }}</p>
		</div>
	</div>
</template>
