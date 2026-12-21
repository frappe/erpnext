<script setup>
import { computed } from "vue";
import { Badge, Button } from "frappe-ui";

import { useFormat } from "../format.js";
import { shortage } from "../tree.js";

const props = defineProps({
	node: { type: Object, required: true },
	forLabel: { type: String, required: true },
	showStock: { type: Boolean, default: true },
});
const emit = defineEmits(["close", "browse"]);

const __ = window.__;
const format = useFormat();
const converted = computed(() => props.node.uom !== props.node.stock_uom);
const short = computed(() => shortage(props.node));
const KINDS = {
	raw: { label: __("Raw Material"), theme: "gray" },
	sub: { label: __("Sub-assembly"), theme: "blue" },
	phantom: { label: __("Phantom"), theme: "violet" },
};
</script>

<template>
	<aside class="w-[20rem] shrink-0 overflow-auto border-l border-outline-gray-1 bg-surface-base">
		<div class="flex items-start gap-2 border-b border-outline-gray-1 px-4 py-3">
			<div class="min-w-0 flex-1">
				<p class="truncate text-xs text-ink-gray-5" :title="node.path.join(' › ')">
					{{ node.path.join(" › ") }}
				</p>
				<h2 class="mt-1 text-lg font-semibold text-ink-gray-9">
					{{ node.item_name || node.item_code }}
				</h2>
				<div class="mt-1.5 flex flex-wrap items-center gap-1.5">
					<span class="text-sm tabular-nums text-ink-gray-5">{{ node.item_code }}</span>
					<Badge :label="KINDS[node.kind].label" :theme="KINDS[node.kind].theme" variant="subtle" />
				</div>
			</div>
			<Button variant="ghost" icon="lucide-x" :aria-label="__('Close')" @click="emit('close')" />
		</div>

		<section class="space-y-2.5 border-b border-outline-gray-1 px-4 py-4">
			<h3 class="text-sm text-ink-gray-5">{{ __("Quantity") }}</h3>
			<dl class="space-y-2 text-sm">
				<div class="flex justify-between gap-3">
					<dt class="shrink-0 text-ink-gray-6">{{ __("In BOM") }}</dt>
					<dd class="text-right tabular-nums text-ink-gray-8">
						{{ format.qty(node.qty) }} {{ __(node.uom) }}
						<span v-if="node.parent_bom_qty !== 1" class="block text-xs text-ink-gray-5">
							{{
								__("per {0} {1}", [format.qty(node.parent_bom_qty), __(node.parent_bom_uom)])
							}}
						</span>
					</dd>
				</div>
				<div v-if="converted" class="flex justify-between gap-3">
					<dt class="shrink-0 text-ink-gray-6">{{ __("Conversion") }}</dt>
					<dd class="text-right tabular-nums text-ink-gray-8">
						1 {{ __(node.uom) }} = {{ format.qty(node.conversion_factor) }}
						{{ __(node.stock_uom) }}
					</dd>
				</div>
				<div v-if="converted" class="flex justify-between gap-3">
					<dt class="shrink-0 text-ink-gray-6">{{ __("Stock Qty") }}</dt>
					<dd class="text-right tabular-nums text-ink-gray-8">
						{{ format.qty(node.stock_qty) }} {{ __(node.stock_uom) }}
					</dd>
				</div>
				<div class="flex justify-between gap-3">
					<dt class="shrink-0 text-ink-gray-6">{{ forLabel }}</dt>
					<dd class="text-right tabular-nums text-ink-gray-8">
						{{ format.qty(node.required_qty) }} {{ __(node.uom) }}
						<span v-if="converted" class="block text-xs text-ink-gray-5">
							= {{ format.qty(node.required_stock_qty) }} {{ __(node.stock_uom) }}
						</span>
					</dd>
				</div>
			</dl>
		</section>

		<section class="space-y-2.5 border-b border-outline-gray-1 px-4 py-4">
			<h3 class="text-sm text-ink-gray-5">{{ __("Cost") }}</h3>
			<dl class="space-y-2 text-sm">
				<div class="flex justify-between gap-3">
					<dt class="shrink-0 text-ink-gray-6">{{ __("Rate") }}</dt>
					<dd class="text-right tabular-nums text-ink-gray-8">
						{{ format.rate(node.base_rate) }} / {{ __(node.uom) }}
					</dd>
				</div>
				<div class="flex justify-between gap-3">
					<dt class="shrink-0 text-ink-gray-6">{{ __("Amount") }}</dt>
					<dd class="text-right tabular-nums text-ink-gray-9">{{ format.money(node.amount) }}</dd>
				</div>
			</dl>
		</section>

		<section
			v-if="showStock && node.kind !== 'phantom'"
			class="space-y-2.5 border-b border-outline-gray-1 px-4 py-4"
		>
			<h3 class="text-sm text-ink-gray-5">{{ __("Stock") }}</h3>
			<dl class="space-y-2 text-sm">
				<div class="flex justify-between gap-3">
					<dt class="shrink-0 text-ink-gray-6">{{ __("Available") }}</dt>
					<dd class="text-right tabular-nums text-ink-gray-8">
						{{ format.qty(node.actual_qty) }} {{ __(node.stock_uom) }}
					</dd>
				</div>
				<div class="flex justify-between gap-3">
					<dt class="shrink-0 text-ink-gray-6">
						{{ node.kind === "sub" ? __("To Make") : __("Shortage") }}
					</dt>
					<dd
						class="flex items-center justify-end gap-1.5 text-right tabular-nums"
						:class="short > 0 ? 'text-ink-gray-8' : 'text-ink-green-5'"
					>
						<span
							v-if="short > 0 && node.kind === 'raw'"
							class="size-1.5 shrink-0 rounded-full bg-surface-red-7"
							aria-hidden="true"
						/>
						{{ short > 0 ? `${format.qty(short)} ${__(node.stock_uom)}` : __("None") }}
					</dd>
				</div>
			</dl>
		</section>

		<div v-if="node.bom_no" class="px-4 py-4">
			<Button
				class="w-full"
				icon-left="lucide-git-fork"
				:label="__('Browse {0}', [node.bom_no])"
				@click="emit('browse', node.bom_no)"
			/>
		</div>
	</aside>
</template>
