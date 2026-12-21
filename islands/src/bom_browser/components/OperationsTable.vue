<script setup>
import { computed } from "vue";
import { List, ListCell, ListHeader, ListHeaderCell, ListRow, ListRows } from "frappe-ui/list";

import { useFormat } from "../format.js";

// The operations of every BOM in the run, deepest level first.
const props = defineProps({ rows: { type: Array, required: true } });

const __ = window.__;
const format = useFormat();
const minutes = computed(() => props.rows.reduce((sum, row) => sum + row.time_in_mins, 0));
const cost = computed(() => props.rows.reduce((sum, row) => sum + row.cost, 0));
const duration = (mins) =>
	mins >= 90 ? __("{0} h", [format.qty(mins / 60)]) : __("{0} min", [format.qty(mins)]);
</script>

<template>
	<div v-if="!rows.length" class="flex flex-col items-center gap-2 py-12 text-center">
		<span class="lucide-cog size-6 text-ink-gray-4" aria-hidden="true" />
		<p class="text-base text-ink-gray-7">{{ __("No operations in this BOM") }}</p>
	</div>
	<div v-else class="overflow-x-auto">
		<div class="min-w-[44rem]">
			<List
				:columns="['minmax(12rem,1fr)', 'minmax(12rem,1fr)', '9rem', '6rem', '7rem']"
				:row-height="52"
			>
				<ListHeader>
					<ListHeaderCell>{{ __("Operation") }}</ListHeaderCell>
					<ListHeaderCell>{{ __("For") }}</ListHeaderCell>
					<ListHeaderCell>{{ __("Workstation") }}</ListHeaderCell>
					<ListHeaderCell class="justify-end">{{ __("Time") }}</ListHeaderCell>
					<ListHeaderCell class="justify-end">{{ __("Cost") }}</ListHeaderCell>
				</ListHeader>
				<ListRows :items="rows" v-slot="{ item }">
					<ListRow>
						<ListCell>
							<span class="truncate text-base text-ink-gray-8">{{ item.operation }}</span>
						</ListCell>
						<ListCell>
							<div class="min-w-0">
								<div class="truncate text-sm text-ink-gray-7">{{ item.item_name }}</div>
								<div class="truncate text-xs tabular-nums text-ink-gray-5">
									{{ item.bom }} ·
									{{ item.level === 0 ? __("top level") : __("level {0}", [item.level]) }}
								</div>
							</div>
						</ListCell>
						<ListCell>
							<span class="truncate text-sm text-ink-gray-7">{{ item.workstation }}</span>
						</ListCell>
						<ListCell class="justify-end">
							<span class="text-sm tabular-nums text-ink-gray-8">{{
								duration(item.time_in_mins)
							}}</span>
						</ListCell>
						<ListCell class="justify-end">
							<span class="text-sm tabular-nums text-ink-gray-8">{{
								format.money(item.cost)
							}}</span>
						</ListCell>
					</ListRow>
				</ListRows>
			</List>
			<div class="flex justify-end gap-6 border-t border-outline-gray-2 px-3 py-3 text-sm">
				<span class="tabular-nums text-ink-gray-5">
					{{ __("{0} operations", [rows.length]) }} · {{ duration(minutes) }}
				</span>
				<span class="tabular-nums text-ink-gray-9">{{ __("Total {0}", [format.money(cost)]) }}</span>
			</div>
		</div>
	</div>
</template>
