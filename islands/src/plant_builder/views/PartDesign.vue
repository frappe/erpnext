<script setup>
import { computed, provide, reactive, ref, watch } from "vue";
import { Button, ScrollArea, TextInput } from "frappe-ui";
import PartRows from "../components/parts/PartRows.vue";
import PartStageCard from "../components/parts/PartStageCard.vue";
import SecondaryItems from "../components/SecondaryItems.vue";
import { __ } from "../lib/api";
import { num } from "../lib/format";
import { EXPANDED_PARTS, READ_ONLY } from "../lib/plant";
import { addRoutingStages, addStage, childrenOf, pathTo, setPartStages, stagesOf } from "../lib/parts";

const props = defineProps({ design: Object, readOnly: Boolean, host: Object });
const emit = defineEmits(["change", "update"]);

const doc = ref(null);
const nodeId = ref(0);
const readOnly = computed(() => props.readOnly);
provide(READ_ONLY, readOnly);
const expanded = reactive(new Set());
provide(EXPANDED_PARTS, expanded);

const rowsKey = (value) =>
	JSON.stringify({
		items: value.items,
		operations: value.operations,
		secondary_items: value.secondary_items || [],
	});
let emittedKey = null;

function load() {
	const value = JSON.parse(
		JSON.stringify({
			items: props.design.items,
			operations: props.design.operations,
			secondary_items: props.design.secondary_items || [],
		})
	);
	value.secondary_items ??= [];
	setPartStages(value);
	doc.value = value;
	emittedKey = rowsKey(value);
	if (nodeId.value && !value.items.some((row) => row.node_id === nodeId.value)) nodeId.value = 0;
}

watch(
	() => rowsKey(props.design),
	(key) => key !== emittedKey && load(),
	{ immediate: true }
);

watch(
	doc,
	(value) => {
		const key = rowsKey(value);
		if (key === emittedKey || readOnly.value) return;
		emittedKey = key;
		emit("change", JSON.parse(key));
	},
	{ deep: true }
);

watch(
	() => props.host.selected,
	(selected) => {
		const part = doc.value.items.find((row) => row.node_id === selected?.[0]);
		if (!part) return;

		const assemblies = pathTo(doc.value.items, num(part.parent_node_id));
		const withOperations = assemblies.filter((row) => stagesOf(doc.value.operations, row.node_id).length);
		nodeId.value = num(withOperations.at(-1)?.node_id);
		assemblies.forEach((row) => expanded.add(row.node_id));
	}
);

const path = computed(() => pathTo(doc.value.items, nodeId.value));
const parts = computed(() => childrenOf(doc.value.items, nodeId.value));
const stages = computed(() =>
	props.design.with_operations ? stagesOf(doc.value.operations, nodeId.value) : []
);
const stageOptions = computed(() =>
	stages.value.map((stage, i) => ({
		label: `${i + 1}. ${stage.operation || __("New Operation")}`,
		operationId: num(stage.operation_id),
	}))
);

function openOperations(id) {
	if (!stagesOf(doc.value.operations, id).length) {
		if (readOnly.value) return;
		addStage(doc.value, id);
	}
	nodeId.value = id;
}

async function addRouting() {
	const id = nodeId.value;
	const operations = await props.host.getRoutingOperations();
	addRoutingStages(doc.value, id, operations);
}

function openLevel(id) {
	nodeId.value = id;
}

const level = computed(() => doc.value.items.find((row) => row.node_id === nodeId.value));
const processLoss = computed(() =>
	nodeId.value ? level.value?.process_loss_percentage : props.design.process_loss_percentage
);
function setProcessLoss(value) {
	if (nodeId.value) level.value.process_loss_percentage = num(value);
	else emit("update", { process_loss_percentage: num(value) });
}

watch(
	() => nodeId.value && !stages.value.length && !parts.value.length,
	(isEmptyAssembly) => isEmptyAssembly && (nodeId.value = 0)
);
const partsOf = (stage) => parts.value.filter((part) => num(part.operation_id) === num(stage.operation_id));
</script>

<template>
	<div v-if="doc" class="flex min-h-0 flex-1 flex-col">
		<ScrollArea class="min-h-0 flex-1" viewport-class="p-5 pb-16">
			<div class="min-w-0 space-y-6">
				<nav v-if="nodeId" class="flex flex-wrap items-center gap-1" :aria-label="__('Assemblies')">
					<Button
						variant="ghost"
						icon-left="lucide-arrow-left"
						:label="design.design_name || design.item_code || __('Finished Good')"
						@click="nodeId = 0"
					/>
					<template v-for="part in path" :key="part.node_id">
						<span class="lucide-chevron-right size-4 text-ink-gray-4" aria-hidden="true" />
						<Button
							variant="ghost"
							:label="part.part_name || part.part_number"
							:class="{ 'font-semibold': part.node_id === nodeId }"
							@click="nodeId = part.node_id"
						/>
					</template>
				</nav>
				<section v-if="design.with_operations" class="space-y-3">
					<h2 class="text-lg-semibold text-ink-gray-8">{{ __("Operations") }}</h2>
					<PartStageCard
						v-for="(stage, i) in stages"
						:key="stage.operation_id"
						:doc="doc"
						:stage="stage"
						:index="i"
						:count="stages.length"
						:parts="partsOf(stage)"
						:stage-options="stageOptions"
						:skips-semi-finished-goods="!!design.skip_semi_finished_goods"
						:host="host"
						:currency="design.currency"
						@open="openOperations"
						@level="openLevel"
					/>
					<div v-if="!readOnly" class="flex gap-2">
						<Button
							icon-left="lucide-plus"
							:label="__('Add Operation')"
							@click="addStage(doc, nodeId)"
						/>
						<Button icon-left="lucide-route" :label="__('Add Routing')" @click="addRouting" />
					</div>
				</section>
				<section v-if="!stages.length" class="space-y-3">
					<h2 class="text-lg-semibold text-ink-gray-8">{{ __("Raw Materials") }}</h2>
					<PartRows
						:doc="doc"
						:parts="parts"
						:node-id="nodeId"
						:with-operations="!!design.with_operations"
						:host="host"
						:currency="design.currency"
						@open="openOperations"
						@level="openLevel"
					/>
				</section>
				<SecondaryItems
					:rows="doc.secondary_items"
					:node-id="nodeId"
					:quantity-label="__('Quantity per Unit')"
					:currency="design.currency"
				>
					<TextInput
						class="w-64"
						:model-value="processLoss || 0"
						type="number"
						variant="outline"
						:label="__('Process Loss %')"
						:description="__('Share of the quantity lost in production')"
						:disabled="readOnly"
						:debounce="300"
						@update:model-value="setProcessLoss"
					/>
				</SecondaryItems>
			</div>
		</ScrollArea>
	</div>
</template>
