<script setup>
import { computed, inject, ref } from "vue";
import { Button, Select, TextInput, Tooltip } from "frappe-ui";
import DeskControl from "./DeskControl.vue";
import { __ } from "../lib/api";
import { num } from "../lib/format";
import { READ_ONLY } from "../lib/plant";
import { COMPONENT_COST, addSecondaryItem, removeSecondaryItem } from "../lib/secondary";

const props = defineProps({
	rows: Array,
	nodeId: { type: Number, default: 0 },
	quantityLabel: { type: String, default: "" },
	currency: String,
});
const readOnly = inject(READ_ONLY, ref(false));

const types = ["Co-Product", "By-Product", "Scrap", "Additional Finished Good"].map((value) => ({
	label: __(value),
	value,
}));
const valuationTypes = ["Valuation Rate", COMPONENT_COST, "Manual"].map((value) => ({
	label: __(value),
	value,
}));

const items = computed(() => props.rows.filter((row) => num(row.bom_node_id) === props.nodeId));
const allocated = computed(() =>
	items.value
		.filter((row) => row.valuation_type === COMPONENT_COST)
		.reduce((total, row) => total + num(row.cost_allocation_per), 0)
);

async function setItem(row, itemCode) {
	if (!itemCode || itemCode === row.item_code) return;
	const { message } = await window.frappe.db.get_value("Item", itemCode, "stock_uom");
	Object.assign(row, { item_code: itemCode, uom: message?.stock_uom || "" });
}
</script>

<template>
	<section v-if="items.length || !readOnly || $slots.default" class="max-w-3xl space-y-3">
		<h2 class="text-lg-semibold text-ink-gray-8">{{ __("Secondary Items") }}</h2>
		<slot />
		<div
			v-for="(row, i) in items"
			:key="row.name || i"
			class="space-y-3 rounded-5 border border-outline-gray-2 bg-surface-base p-3"
		>
			<div class="flex items-end gap-2">
				<div class="grid flex-1 grid-cols-2 items-end gap-3">
					<DeskControl
						:model-value="row.item_code"
						options="Item"
						:label="__('Item')"
						:filters="{ disabled: 0 }"
						@update:model-value="setItem(row, $event)"
					/>
					<Select
						v-model="row.secondary_item_type"
						:options="types"
						variant="outline"
						:label="__('Type')"
						:disabled="readOnly"
					/>
				</div>
				<Tooltip v-if="!readOnly" :text="__('Remove')">
					<Button
						variant="ghost"
						icon="lucide-trash-2"
						:aria-label="__('Remove')"
						@click="removeSecondaryItem(rows, row)"
					/>
				</Tooltip>
			</div>
			<div class="grid grid-cols-2 items-end gap-3" :class="{ 'mr-9': !readOnly }">
				<TextInput
					:model-value="row.qty"
					@update:model-value="row.qty = num($event)"
					type="number"
					variant="outline"
					:label="quantityLabel || __('Quantity')"
					:disabled="readOnly"
				>
					<template v-if="row.uom" #suffix>
						<span class="text-xs text-ink-gray-5">{{ row.uom }}</span>
					</template>
				</TextInput>
				<TextInput
					:model-value="row.process_loss_per"
					@update:model-value="row.process_loss_per = num($event)"
					type="number"
					variant="outline"
					:label="__('Process Loss %')"
					:disabled="readOnly"
				/>
				<Select
					v-model="row.valuation_type"
					:options="valuationTypes"
					variant="outline"
					:label="__('Valuation Type')"
					:disabled="readOnly"
				/>
				<TextInput
					v-if="row.valuation_type === COMPONENT_COST"
					:model-value="row.cost_allocation_per"
					@update:model-value="row.cost_allocation_per = num($event)"
					type="number"
					variant="outline"
					:label="__('Cost Allocation %')"
					:disabled="readOnly"
				/>
				<TextInput
					v-else-if="row.valuation_type === 'Manual'"
					:model-value="row.cost"
					@update:model-value="row.cost = num($event)"
					type="number"
					variant="outline"
					:label="__('Cost ({0})', [currency])"
					:disabled="readOnly"
				/>
				<p v-else class="pb-1.5 text-p-sm text-ink-gray-5">
					{{ __("At the item's valuation rate") }}
				</p>
			</div>
		</div>
		<p v-if="allocated" class="text-p-sm" :class="allocated > 100 ? 'text-ink-red-4' : 'text-ink-gray-5'">
			{{
				__(
					"The finished good keeps {0}% of the raw material cost left after the items valued on their own.",
					[Math.round((100 - allocated) * 100) / 100]
				)
			}}
		</p>
		<Button
			v-if="!readOnly"
			icon-left="lucide-plus"
			:label="__('Add Secondary Item')"
			@click="addSecondaryItem(rows, nodeId)"
		/>
	</section>
</template>
