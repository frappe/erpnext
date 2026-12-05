<script setup>
import { computed } from "vue";
import { Tooltip } from "frappe-ui";
import { List, ListCell, ListHeader, ListHeaderCell, ListRow, ListRows } from "frappe-ui/list";

import { useFormat } from "../format.js";
import { shortage } from "../tree.js";

// The materials a run consumes across every level, one row per item.
const props = defineProps({
	rows: { type: Array, required: true },
	showStock: { type: Boolean, default: true },
	company: { type: String, default: "" },
});

const __ = window.__;
const format = useFormat();
const total = computed(() => props.rows.reduce((sum, row) => sum + row.amount, 0));
const short = computed(() => props.rows.filter((row) => shortage(row) > 0).length);
const columns = computed(() =>
	props.showStock
		? ["minmax(14rem,1fr)", "minmax(9rem,12rem)", "8rem", "7rem", "7rem", "7rem"]
		: ["minmax(14rem,1fr)", "minmax(9rem,12rem)", "8rem", "7rem"]
);
</script>

<template>
	<div class="overflow-x-auto">
		<div class="min-w-[44rem]">
			<List :columns="columns" :row-height="52">
				<ListHeader>
					<ListHeaderCell>{{ __("Raw Material") }}</ListHeaderCell>
					<ListHeaderCell>{{ __("Used In") }}</ListHeaderCell>
					<ListHeaderCell class="justify-end">{{ __("Required") }}</ListHeaderCell>
					<ListHeaderCell v-if="showStock" class="justify-end">
						<Tooltip :text="__('Actual qty in all warehouses of {0}', [company])">
							<span class="inline-flex items-center gap-1">
								{{ __("In Stock") }}
								<span class="lucide-info size-3 text-ink-gray-4" aria-hidden="true" />
							</span>
						</Tooltip>
					</ListHeaderCell>
					<ListHeaderCell v-if="showStock" class="justify-end">{{ __("Shortage") }}</ListHeaderCell>
					<ListHeaderCell class="justify-end">{{ __("Amount") }}</ListHeaderCell>
				</ListHeader>
				<ListRows :items="rows" v-slot="{ item }">
					<ListRow>
						<ListCell>
							<div class="min-w-0">
								<div class="truncate text-base text-ink-gray-8">
									{{ item.item_name || item.item_code }}
								</div>
								<div class="truncate text-xs tabular-nums text-ink-gray-5">
									{{ item.item_code }}
								</div>
							</div>
						</ListCell>
						<ListCell>
							<span class="truncate text-sm text-ink-gray-7" :title="item.used_in.join(', ')">
								{{ item.used_in.join(", ") }}
							</span>
						</ListCell>
						<ListCell class="justify-end">
							<span class="text-base tabular-nums text-ink-gray-8">
								{{ format.qty(item.required_stock_qty) }} {{ __(item.stock_uom) }}
							</span>
						</ListCell>
						<ListCell v-if="showStock" class="justify-end">
							<span class="text-sm tabular-nums text-ink-gray-7"
								>{{ format.qty(item.actual_qty) }} {{ __(item.stock_uom) }}</span
							>
						</ListCell>
						<ListCell v-if="showStock" class="justify-end">
							<span
								v-if="shortage(item) > 0"
								class="flex items-center gap-1.5 text-sm tabular-nums text-ink-gray-8"
							>
								<span
									class="size-1.5 shrink-0 rounded-full bg-surface-red-7"
									aria-hidden="true"
								/>
								{{ format.qty(shortage(item)) }}
							</span>
							<span v-else class="text-sm text-ink-green-5">{{ __("None") }}</span>
						</ListCell>
						<ListCell class="justify-end">
							<span class="text-sm tabular-nums text-ink-gray-8">{{
								format.money(item.amount)
							}}</span>
						</ListCell>
					</ListRow>
				</ListRows>
			</List>
			<div class="flex justify-end gap-6 border-t border-outline-gray-2 px-3 py-3 text-sm">
				<span class="text-ink-gray-5">
					{{ __("{0} materials", [rows.length])
					}}<template v-if="showStock"> · {{ __("{0} short", [short]) }}</template>
				</span>
				<span class="tabular-nums text-ink-gray-9">{{ __("Total {0}", [format.money(total)]) }}</span>
			</div>
		</div>
	</div>
</template>
