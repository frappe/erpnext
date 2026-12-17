<script setup>
import { computed, inject, ref } from "vue";
import { Button, Dropdown, TextInput } from "frappe-ui";
import DeskControl from "../DeskControl.vue";
import { __ } from "../../lib/api";
import { MATERIAL_TONES, STORAGE_OPTIONS, SWATCH } from "../../lib/machines";
import { READ_ONLY, madeItems } from "../../lib/plant";
import { fmt, num, round } from "../../lib/format";

const props = defineProps({
	doc: Object,
	data: { type: Object, default: () => ({}) },
	stageNo: Number,
	packingNo: { type: Number, default: 0 },
	stageOptions: { type: Array, default: () => [] },
});
const readOnly = inject(READ_ONLY, ref(false));

const all = computed(() => props.doc.materials);
const itemFilters = computed(() => {
	const made = [...madeItems(props.doc)];
	return made.length ? { is_stock_item: 1, name: ["not in", made] } : { is_stock_item: 1 };
});
const packing = computed(() => props.doc.packing_materials);
const operationId = computed(() => num(props.doc.stages[props.stageNo - 1]?.operation_id));
const incoming = computed(() =>
	(props.data.inputs || []).filter((row) => row.operation_id === operationId.value)
);
function stageName(operationId) {
	const index = props.doc.stages.findIndex((stage) => num(stage.operation_id) === operationId);
	return props.doc.stages[index]?.operation || __("Operation {0}", [index + 1]);
}
const isPacking = computed(() => props.stageNo === props.packingNo);
const batch = computed(() => num(props.doc.batch_size) || 1);
const stageOf = (row) => num(row.stage_row_id) || 1;
const materials = computed(() =>
	isPacking.value ? packing.value : all.value.filter((row) => stageOf(row) === props.stageNo)
);
const balanceRow = computed(() => materials.value.find((row) => row.is_balance_item));
const factorOf = (row) => num(props.data.weight_factors?.[row.item_code]);
const weightOf = (row) => (factorOf(row) ? num(row.qty) / factorOf(row) : 0);
const ownWeight = computed(() =>
	isPacking.value ? 0 : materials.value.reduce((sum, row) => sum + weightOf(row), 0)
);
const serverInputWeight = computed(() => num(props.data.input_weights?.[operationId.value]));
const carriedWeight = computed(() =>
	incoming.value.length
		? incoming.value.reduce((sum, row) => sum + weightOf(row), 0)
		: Math.max(serverInputWeight.value - ownWeight.value, 0)
);
const inputWeight = computed(() => carriedWeight.value + ownWeight.value);
const percentageOf = (row) => (inputWeight.value ? round((weightOf(row) / inputWeight.value) * 100, 2) : 0);
const itemName = (row) => props.data.items?.[row.item_code]?.item_name || row.item_code;
const uomOf = (row) => props.data.items?.[row.item_code]?.stock_uom || "";
const toneOf = (row) =>
	isPacking.value
		? "bg-surface-gray-3"
		: SWATCH[MATERIAL_TONES[all.value.indexOf(row) % MATERIAL_TONES.length]];

const draft = ref(null);
const shown = (row, field, value) =>
	draft.value?.row === row && draft.value.field === field ? draft.value.text : value;
function edit(row, field, text, apply) {
	draft.value = { row, field, text };
	if (text === "" || !Number.isFinite(Number(text))) return;
	row.is_balance_item = 0;
	apply(row, num(text));
}
const stopEditing = () => (draft.value = null);

const qtyOf = (row) => {
	if (isPacking.value) return round(num(row.qty_per_unit) * batch.value, 3);
	return round(num(row.qty), 3);
};
function setQty(row, value) {
	if (isPacking.value) row.qty_per_unit = value / batch.value;
	else row.qty = value;
}

function setPercentage(row, value) {
	if (!factorOf(row) || value < 0 || value >= 100) return;
	const balanced = all.value.some((m) => m.is_balance_item && m !== row && stageOf(m) <= props.stageNo);
	const weight = balanced
		? (value / 100) * (serverInputWeight.value || inputWeight.value)
		: (value / (100 - value)) * (inputWeight.value - weightOf(row));
	row.qty = round(weight * factorOf(row), 6);
}

const columns = computed(() =>
	isPacking.value
		? "grid-cols-[1rem_minmax(0,1fr)_8rem_1.75rem]"
		: "grid-cols-[1rem_minmax(0,1fr)_8rem_4.5rem_1.75rem]"
);

const setBalance = (row, on) => all.value.forEach((m) => (m.is_balance_item = on && m === row ? 1 : 0));
function remove(row) {
	const rows = isPacking.value ? packing.value : all.value;
	rows.splice(rows.indexOf(row), 1);
}

function moveTo(row, stageNo) {
	if (!isPacking.value && stageNo !== props.packingNo) {
		row.stage_row_id = stageNo;
		return;
	}
	remove(row);
	if (isPacking.value) {
		all.value.push({
			item_code: row.item_code,
			qty: num(row.qty_per_unit) * batch.value,
			is_balance_item: 0,
			stage_row_id: stageNo,
			storage: "Tank",
		});
	} else {
		packing.value.push({ item_code: row.item_code, qty_per_unit: num(row.qty) / batch.value });
	}
}

const rowMenu = (row) => [
	...(isPacking.value
		? []
		: [
				{
					group: __("Storage"),
					options: STORAGE_OPTIONS.map((option) => ({
						label: __(option.label),
						icon: row.storage === option.value ? "lucide-check" : undefined,
						onClick: () => (row.storage = option.value),
					})),
				},
		  ]),
	...(props.stageOptions.length
		? [
				{
					group: __("Move to Operation"),
					options: props.stageOptions.map((option) => ({
						label: option.label,
						onClick: () => moveTo(row, option.stageNo),
					})),
				},
		  ]
		: []),
	{
		group: __("Formula"),
		options: [
			...(isPacking.value
				? []
				: [
						row.is_balance_item
							? {
									label: __("Stop Using as Balance"),
									icon: "lucide-pencil",
									onClick: () => setBalance(row, false),
							  }
							: {
									label: __("Use as Balance"),
									icon: "lucide-scale",
									onClick: () => setBalance(row, true),
							  },
				  ]),
			{ label: __("Remove"), icon: "lucide-trash-2", onClick: () => remove(row) },
		],
	},
];

function add() {
	if (isPacking.value) {
		packing.value.push({ item_code: "", qty_per_unit: 1 });
		return;
	}
	all.value.push({
		item_code: "",
		qty: 0,
		is_balance_item: all.value.length ? 0 : 1,
		stage_row_id: props.stageNo,
		storage: "Tank",
	});
}
</script>

<template>
	<div v-if="materials.length || incoming.length || !readOnly" class="space-y-2">
		<p class="text-xs text-ink-gray-5">{{ isPacking ? __("Packing Materials") : __("Raw Materials") }}</p>
		<div
			v-if="materials.length || incoming.length"
			class="divide-y divide-outline-gray-1 rounded-5 border border-outline-gray-2"
		>
			<div class="grid h-8 items-center gap-2 px-2 text-xs text-ink-gray-5" :class="columns">
				<span />
				<span>{{ __("Item") }}</span>
				<span class="text-right">{{ __("Quantity") }}</span>
				<span v-if="!isPacking" class="text-right">%</span>
				<span />
			</div>
			<div
				v-for="row in incoming"
				:key="`from-${row.from_operation_id}`"
				class="grid h-11 items-center gap-2 px-2"
				:class="columns"
				:title="__('Comes from the previous operation. Do not add it again.')"
			>
				<span class="lucide-corner-down-right size-4 text-ink-gray-5" aria-hidden="true" />
				<TextInput :model-value="itemName(row)" size="sm" class="[&_input]:pr-28" disabled>
					<template #suffix>
						<span class="truncate text-xs text-ink-gray-5">
							{{ __("From {0}", [stageName(row.from_operation_id)]) }}
						</span>
					</template>
				</TextInput>
				<TextInput
					:model-value="round(num(row.qty), 3)"
					type="number"
					size="sm"
					class="[&_input]:text-right"
					:class="{ '[&_input]:pr-12': uomOf(row) }"
					disabled
				>
					<template v-if="uomOf(row)" #suffix>
						<span class="text-xs text-ink-gray-5">{{ uomOf(row) }}</span>
					</template>
				</TextInput>
				<TextInput
					v-if="!isPacking"
					:model-value="percentageOf(row)"
					type="number"
					size="sm"
					class="[&_input]:text-right"
					disabled
				/>
				<span />
			</div>
			<div
				v-for="(row, i) in materials"
				:key="row.name || i"
				class="grid h-11 items-center gap-2 px-2"
				:class="columns"
			>
				<span
					v-if="row.is_balance_item"
					class="lucide-scale size-4 text-ink-gray-6"
					:title="__('Balance item')"
				/>
				<span
					v-else
					class="size-4 rounded-full border border-outline-gray-3"
					:class="toneOf(row)"
					:title="isPacking ? '' : __(row.storage || 'Tank')"
				/>
				<DeskControl v-model="row.item_code" options="Item" :filters="itemFilters" />
				<TextInput
					:model-value="shown(row, 'qty', qtyOf(row))"
					type="number"
					size="sm"
					class="[&_input]:text-right"
					:class="{ '[&_input]:bg-surface-base': !readOnly, '[&_input]:pr-12': uomOf(row) }"
					:disabled="readOnly"
					:title="
						row.is_balance_item
							? __('Worked out by the formula. Type a quantity to set it yourself.')
							: uomOf(row)
					"
					@update:model-value="edit(row, 'qty', $event, setQty)"
					@blur="stopEditing"
				>
					<template v-if="uomOf(row)" #suffix>
						<span class="text-xs text-ink-gray-5">{{ uomOf(row) }}</span>
					</template>
				</TextInput>
				<TextInput
					v-if="!isPacking"
					:model-value="shown(row, 'percentage', percentageOf(row))"
					type="number"
					size="sm"
					class="[&_input]:text-right"
					:class="{ '[&_input]:bg-surface-base': !readOnly }"
					:disabled="readOnly || !factorOf(row)"
					@update:model-value="edit(row, 'percentage', $event, setPercentage)"
					@blur="stopEditing"
				/>
				<Dropdown v-if="!readOnly" :options="rowMenu(row)">
					<Button variant="ghost" size="sm" icon="lucide-ellipsis" :aria-label="__('More')" />
				</Dropdown>
			</div>
		</div>
		<p v-if="balanceRow?.item_code" class="text-xs text-ink-gray-5">
			{{
				__(
					"{0} is the balance item. Its quantity is worked out so the batch makes the finished good weight after each operation's yield. Type a quantity to set it yourself.",
					[data.items?.[balanceRow.item_code]?.item_name || balanceRow.item_code]
				)
			}}
		</p>
		<Button
			v-if="!readOnly"
			size="sm"
			icon-left="lucide-plus"
			:label="isPacking ? __('Add Packing Material') : __('Add Raw Material')"
			@click="add"
		/>
	</div>
</template>
