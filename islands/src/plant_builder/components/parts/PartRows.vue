<script setup>
import { computed, inject, ref } from "vue";
import { Badge, Button, Dropdown, TextInput, Tooltip } from "frappe-ui";
import DeskControl from "../DeskControl.vue";
import AssemblyOperations from "./AssemblyOperations.vue";
import { __ } from "../../lib/api";
import { num } from "../../lib/format";
import { EXPANDED_PARTS, READ_ONLY } from "../../lib/plant";
import {
	addPart,
	childrenOf,
	hasChildren,
	pathTo,
	removePart,
	stagesOf,
	usesExistingBom,
} from "../../lib/parts";

const props = defineProps({
	doc: Object,
	parts: Array,
	nodeId: Number,
	operationId: { type: Number, default: 0 },
	stageOptions: { type: Array, default: () => [] },
	withOperations: Boolean,
	depth: { type: Number, default: 0 },
	parentName: { type: String, default: "" },
	host: Object,
	currency: String,
	finishedGood: String,
	skipsSemiFinishedGoods: Boolean,
});
const readOnly = inject(READ_ONLY, ref(false));
const expanded = inject(EXPANDED_PARTS);
const adding = ref("");

const columns = "grid-cols-[1.75rem_minmax(0,1fr)_minmax(0,1fr)_4.5rem_5.5rem_6.5rem_1.75rem]";
const selected = computed(() => new Set(props.host.selected || []));
const isAssembly = (part) => hasChildren(props.doc.items, part) || usesExistingBom(props.doc.items, part);
const canOpen = (part) => !part.exclude_from_bom && !usesExistingBom(props.doc.items, part);
const operationCount = (part) => (canOpen(part) ? stagesOf(props.doc.operations, part.node_id).length : 0);
const isExpandable = (part) =>
	canOpen(part) && (operationCount(part) || hasChildren(props.doc.items, part) || !readOnly.value);
const isExpanded = (part) => isExpandable(part) && expanded.has(part.node_id);

function expand(part, open = true) {
	if (open) expanded.add(part.node_id);
	else expanded.delete(part.node_id);
	if (operationCount(part)) props.host.setLevel(open ? part.node_id : props.nodeId);
}

function expandLabel(part) {
	if (operationCount(part)) return __("Show Operations");
	return hasChildren(props.doc.items, part) ? __("Show Materials") : __("Add Materials");
}

function addOperation(part) {
	props.host.addOperation(part.node_id);
	expand(part);
}
const itemFilters = computed(() => {
	const assemblies = [
		props.finishedGood,
		...pathTo(props.doc.items, props.nodeId).map((row) => row.item_code),
	];
	const blocked = assemblies.filter(Boolean);
	return blocked.length ? { disabled: 0, name: ["not in", blocked] } : { disabled: 0 };
});
const indent = computed(() => ({ paddingLeft: `${props.depth * 1.25}rem` }));
const amount = (part) => window.format_currency(num(part.amount), props.currency);
const image = (part) => props.host.images?.[part.item_code];
const changeTone = { Added: "bg-surface-green-3", "Quantity Changed": "bg-surface-amber-3" };

async function getItem(itemCode) {
	const { message } = await window.frappe.db.get_value("Item", itemCode, ["item_name", "stock_uom"]);
	return { item_code: itemCode, ...(message || {}) };
}

async function setItem(part, itemCode) {
	if (!itemCode || itemCode === part.item_code) return;
	const item = await getItem(itemCode);
	Object.assign(part, { item_code: itemCode, item_name: item.item_name, uom: item.stock_uom, bom_no: "" });
}

async function add(itemCode) {
	if (!itemCode) return;
	addPart(props.doc, props.nodeId, await getItem(itemCode), props.operationId);
	adding.value = "";
}

const run = (action, part) => props.host.run(action, part.node_id);

async function addRouting(part) {
	await props.host.addRouting(part.node_id);
	expand(part);
}

function rowMenu(part) {
	if (part.exclude_from_bom) {
		return [
			{
				label: __("Add Back to BOM"),
				icon: "lucide-rotate-ccw",
				onClick: () => (part.exclude_from_bom = 0),
			},
		];
	}

	return [
		...(props.stageOptions.length > 1 ? [moveMenu(part)] : []),
		{ group: __("Materials"), options: materialOptions(part) },
		{ group: __("Item"), options: itemOptions(part) },
		{
			group: __("Remove"),
			options: [
				{
					label: part.source === "Manual" ? __("Remove") : __("Remove from BOM"),
					icon: "lucide-trash-2",
					onClick: () => removePart(props.doc, part),
				},
			],
		},
	];
}

const moveMenu = (part) => ({
	group: __("Move to Operation"),
	options: props.stageOptions.map((option) => ({
		label: option.label,
		icon: num(part.operation_id) === option.operationId ? "lucide-check" : undefined,
		onClick: () => (part.operation_id = option.operationId),
	})),
});

function materialOptions(part) {
	if (usesExistingBom(props.doc.items, part)) {
		return [
			{ label: __("Change Existing BOM"), onClick: () => run("include_existing_bom", part) },
			{
				label: __("Remove Existing BOM"),
				onClick: () => Object.assign(part, { bom_no: "", do_not_explode: 1 }),
			},
		];
	}

	return [
		{ label: expandLabel(part), onClick: () => expand(part) },
		...(props.withOperations && !operationCount(part)
			? [
					{ label: __("Add Operations"), onClick: () => addOperation(part) },
					{ label: __("Add Routing"), onClick: () => addRouting(part) },
			  ]
			: []),
		...(hasChildren(props.doc.items, part)
			? [
					{
						label: __("Add Secondary Item"),
						onClick: () => props.host.addSecondaryItem(part.node_id),
					},
					{
						label: num(part.process_loss_percentage)
							? __("Process Loss {0}%", [part.process_loss_percentage])
							: __("Set Process Loss"),
						onClick: () => run("process_loss", part),
					},
			  ]
			: []),
		...(part.item_code
			? [
					{ label: __("Get Items from BOM"), onClick: () => run("get_items_from_bom", part) },
					{ label: __("Include Existing BOM"), onClick: () => run("include_existing_bom", part) },
			  ]
			: []),
	];
}

function itemOptions(part) {
	const options = [];
	if (part.item_code) {
		const label = props.host.hasGeometry(part.node_id) ? __("Set Item Image") : __("Upload Item Image");
		options.push({ label, icon: "lucide-image", onClick: () => run("image", part) });
	}
	if (part.source === "Manual" && props.host.hasModel) {
		options.push(
			part.model_file
				? { label: __("Place in Model"), icon: "lucide-move-3d", onClick: () => run("place", part) }
				: { label: __("Add 3D Model"), icon: "lucide-box", onClick: () => run("upload_model", part) }
		);
	}
	return options;
}
</script>

<template>
	<div :class="{ 'space-y-2': !depth }">
		<div
			class="divide-y divide-outline-gray-1"
			:class="{ 'rounded-5 border border-outline-gray-2': !depth }"
		>
			<div
				v-if="!depth"
				class="grid h-8 items-center gap-2 px-2 text-xs text-ink-gray-5"
				:class="columns"
			>
				<span />
				<span class="pl-7">{{ __("Part") }}</span>
				<span class="pl-2">{{ __("Item") }}</span>
				<span class="pr-2 text-right">{{ __("Quantity") }}</span>
				<span class="pl-2">{{ __("UOM") }}</span>
				<span class="text-right">{{ __("Amount") }}</span>
				<span />
			</div>
			<template v-for="part in parts" :key="part.name || part.node_id">
				<div
					class="grid min-h-11 cursor-pointer items-center gap-2 px-2"
					:class="[
						columns,
						{
							'bg-surface-gray-2': selected.has(part.node_id),
							'opacity-60': part.exclude_from_bom,
						},
					]"
					@click="host.select([part.node_id])"
				>
					<button
						type="button"
						class="flex size-7 items-center justify-center overflow-hidden rounded bg-surface-gray-2"
						:title="__('Set Item Image')"
						:disabled="!part.item_code || readOnly"
						@click.stop="run('image', part)"
					>
						<img v-if="image(part)" :src="image(part)" alt="" class="size-full object-contain" />
						<span v-else-if="part.item_code" class="lucide-image size-4 text-ink-gray-5" />
					</button>
					<div class="flex min-w-0 items-center gap-1" :style="indent">
						<Tooltip v-if="isExpandable(part)" :text="expandLabel(part)">
							<Button
								variant="ghost"
								size="sm"
								:icon="isExpanded(part) ? 'lucide-chevron-down' : 'lucide-chevron-right'"
								:aria-label="expandLabel(part)"
								:aria-expanded="isExpanded(part)"
								:class="{
									'opacity-40': !operationCount(part) && !hasChildren(doc.items, part),
								}"
								@click.stop="expand(part, !isExpanded(part))"
							/>
						</Tooltip>
						<span v-else class="size-7 shrink-0" />
						<span
							v-if="changeTone[part.change_type]"
							class="size-1.5 shrink-0 rounded-full"
							:class="changeTone[part.change_type]"
							:title="__(part.change_type)"
						/>
						<span
							class="truncate text-base text-ink-gray-8"
							:class="{
								'font-medium': isAssembly(part),
								'line-through': part.exclude_from_bom,
							}"
							:title="part.part_name || part.part_number"
						>
							{{ part.part_name || part.part_number }}
						</span>
						<Badge
							v-if="usesExistingBom(doc.items, part)"
							:label="__('BOM')"
							size="sm"
							:title="part.bom_no"
						/>
						<Button
							v-if="operationCount(part)"
							variant="ghost"
							size="sm"
							:label="
								operationCount(part) === 1
									? __('1 operation')
									: __('{0} operations', [operationCount(part)])
							"
							@click.stop="expand(part, !isExpanded(part))"
						/>
					</div>
					<DeskControl
						:model-value="part.item_code"
						options="Item"
						:filters="itemFilters"
						:new-doc-values="() => host.newItemValues(part.node_id)"
						:disabled="!!part.exclude_from_bom"
						@update:model-value="setItem(part, $event)"
						@click.stop
					/>
					<TextInput
						v-model.number="part.qty"
						type="number"
						size="sm"
						class="[&_input]:text-right"
						:disabled="readOnly || !!part.exclude_from_bom"
						:title="
							num(part.design_quantity) && num(part.design_quantity) !== num(part.qty)
								? __('Design file: {0}', [part.design_quantity])
								: ''
						"
						@click.stop
					/>
					<DeskControl
						:model-value="part.uom"
						options="UOM"
						query="erpnext.controllers.queries.get_item_uom_query"
						:filters="{ item_code: part.item_code }"
						:disabled="!part.item_code || !!part.exclude_from_bom"
						@update:model-value="Object.assign(part, { uom: $event, conversion_factor: 0 })"
						@click.stop
					/>
					<span class="truncate text-right text-sm tabular-nums text-ink-gray-7">{{
						amount(part)
					}}</span>
					<Dropdown v-if="!readOnly" :options="rowMenu(part)" @click.stop>
						<Button variant="ghost" size="sm" icon="lucide-ellipsis" :aria-label="__('More')" />
					</Dropdown>
				</div>
				<div
					v-if="isExpanded(part) && operationCount(part)"
					class="bg-surface-gray-1 py-3 pr-3"
					:style="{ paddingLeft: `${depth * 1.25 + 2.75}rem` }"
				>
					<AssemblyOperations
						:doc="doc"
						:node-id="part.node_id"
						:skips-semi-finished-goods="skipsSemiFinishedGoods"
						:host="host"
						:currency="currency"
						:finished-good="finishedGood"
					/>
				</div>
				<PartRows
					v-else-if="isExpanded(part)"
					:doc="doc"
					:parts="childrenOf(doc.items, part.node_id)"
					:node-id="part.node_id"
					:with-operations="withOperations"
					:depth="depth + 1"
					:parent-name="part.part_name || part.part_number"
					:host="host"
					:currency="currency"
					:finished-good="finishedGood"
					:skips-semi-finished-goods="skipsSemiFinishedGoods"
				/>
			</template>
			<div v-if="!readOnly" class="grid h-11 items-center gap-2 px-2" :class="columns">
				<span />
				<div class="col-span-2 flex items-center gap-1" :style="indent">
					<span class="lucide-plus mx-1.5 size-4 shrink-0 text-ink-gray-5" aria-hidden="true" />
					<DeskControl
						v-model="adding"
						class="min-w-0 flex-1"
						options="Item"
						:placeholder="
							depth ? __('Add raw material to {0}', [parentName]) : __('Add raw material')
						"
						:filters="itemFilters"
						@update:model-value="add"
					/>
				</div>
			</div>
			<p v-else-if="!parts.length && !depth" class="px-3 py-3 text-p-sm text-ink-gray-5">
				{{ __("No raw materials") }}
			</p>
		</div>
	</div>
</template>
