<script setup>
import { computed, ref, watch } from "vue";
import { Badge, FormControl, Skeleton, TabButtons, TextInput } from "frappe-ui";
import { useHost } from "@framework/ui/island";

import { useBomTree } from "./api.js";
import { createFormat, provideFormat } from "./format.js";
import { buildTree, explode, flatten, operationsFor, shortage } from "./tree.js";
import BomTree from "./components/BomTree.vue";
import ExplodedTable from "./components/ExplodedTable.vue";
import NodeDetail from "./components/NodeDetail.vue";
import OperationsTable from "./components/OperationsTable.vue";

const props = defineProps({ bom: { type: String, required: true } });
const emit = defineEmits(["loaded", "browse"]);

const __ = window.__;
const host = useHost();
const call = useBomTree(() => props.bom);
const data = computed(() => (call.data?.bom ? call.data : null));
const format = createFormat(host, () => data.value?.currency);
provideFormat(format);

const qty_to_produce = ref(1);
// A text field, not type="number": no spinner arrows, and desk's flt reads "1,000" in the user's
// number format.
const parse_qty = (value) => (window.flt ? window.flt(value) : Number(value)) || 0;
const qty = computed(() => Math.max(parse_qty(qty_to_produce.value), 0));
// Select the whole qty on focus. The mouseup of the click that focused the field would put the
// caret back and drop the selection, so that one mouseup is cancelled.
let keep_selection = false;
const select_all = (event) => {
	event.target.select();
	keep_selection = true;
};
const keep_select_all = (event) => {
	if (keep_selection) event.preventDefault();
	keep_selection = false;
};
const view = ref("structure");
const query = ref("");
const expanded = ref([]);
const selected_id = ref("");

const tree = computed(() => (data.value ? buildTree(data.value.items, qty.value) : []));
const nodes = computed(() => flatten(tree.value));
const exploded = computed(() => explode(tree.value));
const operations = computed(() => (data.value ? operationsFor(data.value, qty.value, nodes.value) : []));
const selected = computed(() => nodes.value.find((node) => node.name === selected_id.value) || null);
const for_label = computed(() => __("For {0} {1}", [format.qty(qty.value), __(data.value?.bom.uom)]));

// A new BOM opens at its own quantity, with the first level of sub-assemblies open.
watch(
	() => data.value?.bom.name,
	(name) => {
		if (!name) return;
		qty_to_produce.value = data.value.bom.quantity;
		query.value = "";
		selected_id.value = "";
		expanded.value = [
			"root",
			...tree.value.filter((node) => node.children.length).map((node) => node.name),
		];
		emit("loaded", data.value.bom);
	},
	{ immediate: true }
);

// While searching, show the matches and the branches that lead to them, all open.
const hits = computed(() => {
	const text = query.value.trim().toLowerCase();
	if (!text) return null;
	const direct = new Set();
	const keep = new Set();
	for (const node of nodes.value) {
		const fields = [node.item_name, node.item_code, node.bom_no];
		if (!fields.some((value) => (value || "").toLowerCase().includes(text))) continue;
		direct.add(node.name);
		const parts = node.name.split(".");
		parts.forEach((_, index) => keep.add(parts.slice(0, index + 1).join(".")));
	}
	return { direct, keep };
});
const prune = (list, keep) =>
	list
		.filter((node) => keep.has(node.name))
		.map((node) => ({ ...node, children: prune(node.children, keep) }));
const tree_expanded = computed({
	get: () => (hits.value ? ["root", ...hits.value.keep] : expanded.value),
	set: (value) => {
		if (!hits.value) expanded.value = value;
	},
});

// The finished good is the root of the tree.
const root = computed(() => {
	const bom = data.value?.bom;
	if (!bom) return [];
	const per_unit = bom.quantity ? bom.base_total_cost / bom.quantity : 0;
	return [
		{
			name: "root",
			kind: "root",
			item_code: bom.item,
			item_name: bom.item_name,
			bom_no: bom.name,
			qty: bom.quantity,
			uom: bom.uom,
			stock_qty: bom.quantity,
			stock_uom: bom.uom,
			required_qty: qty.value,
			required_stock_qty: qty.value,
			actual_qty: bom.actual_qty,
			base_rate: per_unit,
			amount: per_unit * qty.value,
			children: hits.value ? prune(tree.value, hits.value.keep) : tree.value,
		},
	];
});

const stats = computed(() => {
	const bom = data.value.bom;
	const short = exploded.value.filter((row) => shortage(row) > 0).length;
	const per_unit = bom.quantity ? bom.base_total_cost / bom.quantity : 0;
	return [
		{ label: __("Levels"), value: Math.max(0, ...nodes.value.map((node) => node.level)) },
		{ label: __("Sub-assemblies"), value: nodes.value.filter((node) => node.kind !== "raw").length },
		{ label: __("Raw Materials"), value: exploded.value.length },
		data.value.show_stock && { label: __("Short for This Run"), value: short, negative: short > 0 },
		{
			label: __("Cost for {0} {1}", [format.qty(qty.value), __(bom.uom)]),
			value: format.money(per_unit * qty.value),
			// for a qty of 1 the unit cost repeats the total
			sub: qty.value !== 1 ? __("{0} per {1}", [format.money(per_unit), __(bom.uom)]) : "",
		},
	].filter(Boolean);
});

const status = computed(() => {
	const bom = data.value.bom;
	if (bom.docstatus === 0) return { label: __("Draft"), theme: "red" };
	if (bom.docstatus === 2) return { label: __("Cancelled"), theme: "red" };
	if (!bom.is_active) return { label: __("Inactive"), theme: "gray" };
	if (bom.is_default) return { label: __("Default"), theme: "green" };
	return null;
});

// Our own text, not the server's message: that message echoes the BOM name from the URL, and
// frappe-ui's ErrorMessage renders HTML, so a crafted link could plant markup on the page.
const error_text = computed(() => {
	const type = call.error?.type;
	if (type === "PermissionError") return __("You do not have permission to read BOM {0}", [props.bom]);
	if (type === "DoesNotExistError") return __("BOM {0} not found", [props.bom]);
	return __("Could not load BOM {0}", [props.bom]);
});

const views = [
	{ label: __("Structure"), value: "structure" },
	{ label: __("Exploded Materials"), value: "exploded" },
	{ label: __("Operations"), value: "operations" },
];
</script>

<template>
	<p v-if="call.error" role="alert" class="p-5 text-sm text-ink-red-7">{{ error_text }}</p>

	<div v-else-if="!data" class="space-y-4 p-5" aria-busy="true">
		<Skeleton class="h-8 w-72" />
		<Skeleton class="h-20 w-full" />
		<Skeleton class="h-96 w-full" />
	</div>

	<div v-else class="flex h-full min-h-0">
		<div class="min-w-0 flex-1 overflow-auto">
			<div class="space-y-5 px-3 pb-10 pt-5 sm:px-5">
				<div class="flex flex-wrap items-end gap-4">
					<div class="min-w-0 flex-1">
						<div class="flex flex-wrap items-center gap-2">
							<h1 class="truncate text-2xl text-ink-gray-9">
								{{ data.bom.item_name || data.bom.item }}
							</h1>
							<Badge
								v-if="status"
								:label="status.label"
								:theme="status.theme"
								variant="subtle"
							/>
						</div>
						<p class="mt-1 text-sm tabular-nums text-ink-gray-5">
							{{ data.bom.item }} · {{ data.bom.name }} ·
							{{ __("makes {0} {1}", [format.qty(data.bom.quantity), __(data.bom.uom)]) }}
						</p>
					</div>
					<div class="w-44">
						<FormControl
							v-model="qty_to_produce"
							type="text"
							inputmode="decimal"
							:label="__('Qty to Produce ({0})', [__(data.bom.uom)])"
							@focus="select_all"
							@mouseup="keep_select_all"
						/>
					</div>
				</div>

				<div
					class="grid grid-cols-2 gap-y-4 rounded-lg border border-outline-gray-1 py-3 sm:divide-x sm:divide-outline-gray-1"
					:class="stats.length === 5 ? 'sm:grid-cols-5' : 'sm:grid-cols-4'"
				>
					<div v-for="stat in stats" :key="stat.label" class="min-w-0 px-4">
						<p class="truncate text-sm text-ink-gray-5">{{ stat.label }}</p>
						<p
							class="mt-1 truncate text-xl tabular-nums"
							:class="stat.negative ? 'text-ink-red-5' : 'text-ink-gray-9'"
						>
							{{ stat.value }}
						</p>
						<p v-if="stat.sub" class="truncate text-xs tabular-nums text-ink-gray-5">
							{{ stat.sub }}
						</p>
					</div>
				</div>

				<div class="flex flex-wrap items-center gap-2">
					<TabButtons v-model="view" :options="views" />
					<div v-if="view === 'structure'" class="ml-auto">
						<TextInput
							v-model="query"
							class="w-52"
							:placeholder="__('Find item or BOM')"
							:aria-label="__('Find in tree')"
						>
							<template #prefix>
								<span class="lucide-search size-4 text-ink-gray-5" aria-hidden="true" />
							</template>
						</TextInput>
					</div>
				</div>

				<template v-if="view === 'structure'">
					<BomTree
						v-if="!hits || hits.keep.size"
						v-model:expanded="tree_expanded"
						:nodes="root"
						:selected-id="selected_id"
						:matches="hits ? hits.direct : null"
						:for-label="for_label"
						:show-stock="data.show_stock"
						:company="data.bom.company"
						@select="(node) => (selected_id = node.name)"
					/>
					<div v-else class="flex flex-col items-center gap-2 py-12 text-center">
						<span class="lucide-search-x size-6 text-ink-gray-4" aria-hidden="true" />
						<p class="text-base text-ink-gray-7">
							{{ __("Nothing in this BOM matches {0}", [query]) }}
						</p>
					</div>
					<p class="text-xs text-ink-gray-5">
						{{
							__(
								"Quantities are in the BOM row's UOM. The stock UOM equivalent is shown below when it differs."
							)
						}}
					</p>
				</template>
				<ExplodedTable
					v-else-if="view === 'exploded'"
					:rows="exploded"
					:show-stock="data.show_stock"
					:company="data.bom.company"
				/>
				<OperationsTable v-else :rows="operations" />
			</div>
		</div>

		<NodeDetail
			v-if="selected && view === 'structure'"
			:node="selected"
			:for-label="for_label"
			:show-stock="data.show_stock"
			@close="selected_id = ''"
			@browse="(bom) => emit('browse', bom)"
		/>
	</div>
</template>
