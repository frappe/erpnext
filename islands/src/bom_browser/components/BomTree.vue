<script setup>
import { Badge, Tooltip, Tree } from "frappe-ui";

import { useFormat } from "../format.js";
import QtyCell from "./QtyCell.vue";
import StockCell from "./StockCell.vue";

// The multi-level BOM as a tree: the finished good is the root, connector lines join each row to
// its parent, and fixed-width columns sit on the right so they line up at every depth.
defineProps({
	nodes: { type: Array, required: true },
	selectedId: { type: String, default: "" },
	matches: { type: Set, default: null },
	forLabel: { type: String, required: true },
	showStock: { type: Boolean, default: true },
	company: { type: String, default: "" },
});
const expanded = defineModel("expanded", { type: Array, required: true });
const emit = defineEmits(["select"]);

const __ = window.__;
const format = useFormat();
const ICONS = { root: "lucide-package", sub: "lucide-layers", phantom: "lucide-ghost", raw: "lucide-box" };
</script>

<template>
	<div class="overflow-x-auto">
		<div class="min-w-[48rem]">
			<div
				class="flex items-center gap-3 border-b border-outline-gray-1 px-1.5 pb-2 text-sm text-ink-gray-5"
			>
				<span class="min-w-0 flex-1">{{ __("Item") }}</span>
				<span class="w-28 shrink-0 text-right">{{ __("Qty in BOM") }}</span>
				<span class="w-28 shrink-0 text-right">{{ forLabel }}</span>
				<div v-if="showStock" class="flex w-24 shrink-0 justify-end">
					<Tooltip :text="__('Actual qty in all warehouses of {0}', [company])">
						<span class="inline-flex items-center gap-1">
							{{ __("In Stock") }}
							<span class="lucide-info size-3 text-ink-gray-4" aria-hidden="true" />
						</span>
					</Tooltip>
				</div>
				<span class="w-28 shrink-0 text-right">{{ __("Amount") }}</span>
			</div>

			<Tree
				v-model:expanded="expanded"
				:nodes="nodes"
				node-key="name"
				guides="connectors"
				class="pt-1"
				style="--tree-row-height: 52px; --tree-indent: 28px"
			>
				<template #item="{ node, expanded: open, hasChildren, toggle }">
					<div
						class="flex min-h-[52px] min-w-0 flex-1 cursor-pointer items-center gap-3 rounded-4"
						:class="node.name === selectedId ? 'bg-surface-gray-2' : 'hover:bg-surface-gray-1'"
						@click.stop="node.kind === 'root' ? toggle() : emit('select', node)"
					>
						<div class="flex min-w-0 flex-1 items-center gap-1.5">
							<button
								v-if="hasChildren"
								type="button"
								class="flex size-5 shrink-0 items-center justify-center rounded-4 text-ink-gray-5 hover:bg-surface-gray-3"
								:aria-label="
									open
										? __('Collapse {0}', [node.item_name])
										: __('Expand {0}', [node.item_name])
								"
								@click.stop="toggle()"
							>
								<span
									class="lucide-chevron-right size-3.5 transition-transform"
									:class="open ? 'rotate-90' : ''"
									aria-hidden="true"
								/>
							</button>
							<span v-else class="size-5 shrink-0" aria-hidden="true" />
							<span
								class="size-4 shrink-0"
								:class="[
									ICONS[node.kind],
									node.kind === 'root' ? 'text-ink-gray-8' : 'text-ink-gray-5',
								]"
								aria-hidden="true"
							/>
							<div class="min-w-0">
								<div
									class="truncate"
									:class="[
										node.kind === 'root'
											? 'text-base font-semibold text-ink-gray-9'
											: 'text-base',
										matches?.has(node.name)
											? 'text-ink-blue-link'
											: node.kind !== 'root'
											? 'text-ink-gray-8'
											: '',
									]"
									:title="node.item_name"
								>
									{{ node.item_name || node.item_code }}
								</div>
								<div class="truncate text-xs tabular-nums text-ink-gray-5">
									{{ node.item_code
									}}<template v-if="node.bom_no"> · {{ node.bom_no }}</template>
									<template v-if="hasChildren && !open">
										· {{ __("{0} components", [node.children.length]) }}
									</template>
								</div>
							</div>
							<Badge
								v-if="node.kind === 'phantom'"
								:label="__('Phantom')"
								theme="violet"
								variant="subtle"
								class="shrink-0"
							/>
						</div>

						<div class="w-28 shrink-0">
							<QtyCell
								:qty="node.qty"
								:uom="node.uom"
								:stock-qty="node.stock_qty"
								:stock-uom="node.stock_uom"
								:note="
									node.kind === 'root'
										? __('BOM Quantity')
										: node.parent_bom_qty !== 1
										? __('per {0} {1}', [
												format.qty(node.parent_bom_qty),
												__(node.parent_bom_uom),
										  ])
										: ''
								"
							/>
						</div>
						<div class="w-28 shrink-0">
							<QtyCell
								:qty="node.required_qty"
								:uom="node.uom"
								:stock-qty="node.required_stock_qty"
								:stock-uom="node.stock_uom"
							/>
						</div>
						<div v-if="showStock" class="w-24 shrink-0">
							<StockCell :node="node" />
						</div>
						<div class="w-28 shrink-0 text-right">
							<div
								class="tabular-nums"
								:class="
									node.kind === 'root'
										? 'text-base font-semibold text-ink-gray-9'
										: 'text-base text-ink-gray-8'
								"
							>
								{{ format.money(node.amount) }}
							</div>
							<div class="truncate text-xs tabular-nums text-ink-gray-5">
								{{ format.rate(node.base_rate) }}/{{ __(node.uom) }}
							</div>
						</div>
					</div>
				</template>
			</Tree>
		</div>
	</div>
</template>
