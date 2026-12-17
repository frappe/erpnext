<script setup>
import { computed, provide, reactive, ref, watch } from "vue";
import { Button, ScrollArea } from "frappe-ui";
import AssemblyOperations from "../components/parts/AssemblyOperations.vue";
import PartRows from "../components/parts/PartRows.vue";
import { __ } from "../lib/api";
import { num } from "../lib/format";
import { EXPANDED_PARTS, READ_ONLY } from "../lib/plant";
import { childrenOf, pathTo, stagesOf } from "../lib/parts";

const props = defineProps({ design: Object, readOnly: Boolean, host: Object });
const emit = defineEmits(["change"]);

const doc = ref(null);
const readOnly = computed(() => props.readOnly);
provide(READ_ONLY, readOnly);
const expanded = reactive(new Set());
provide(EXPANDED_PARTS, expanded);

const rowsKey = (value) => JSON.stringify({ items: value.items, operations: value.operations });
let emittedKey = null;

function load() {
	const value = JSON.parse(rowsKey(props.design));
	doc.value = value;
	emittedKey = rowsKey(value);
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
		emit("change", { items: JSON.parse(key).items });
	},
	{ deep: true }
);

watch(
	() => props.host.selected,
	(selected) => {
		const part = doc.value.items.find((row) => row.node_id === selected?.[0]);
		if (!part) return;

		pathTo(doc.value.items, num(part.parent_node_id)).forEach((row) => expanded.add(row.node_id));
	}
);

const hasStages = computed(
	() => !!props.design.with_operations && stagesOf(doc.value.operations, 0).length > 0
);
</script>

<template>
	<div v-if="doc" class="flex min-h-0 flex-1 flex-col">
		<component
			:is="host.hasModel ? ScrollArea : 'div'"
			v-bind="
				host.hasModel ? { class: 'min-h-0 flex-1', viewportClass: 'p-5 pb-16' } : { class: 'py-5' }
			"
		>
			<section class="min-w-0 space-y-3">
				<h2 class="text-lg-semibold text-ink-gray-8">{{ __("Materials") }}</h2>
				<AssemblyOperations
					v-if="hasStages"
					:doc="doc"
					:node-id="0"
					:skips-semi-finished-goods="!!design.skip_semi_finished_goods"
					:host="host"
					:currency="design.currency"
					:finished-good="design.item_code"
				/>
				<template v-else>
					<PartRows
						:doc="doc"
						:parts="childrenOf(doc.items, 0)"
						:node-id="0"
						:with-operations="!!design.with_operations"
						:skips-semi-finished-goods="!!design.skip_semi_finished_goods"
						:host="host"
						:currency="design.currency"
						:finished-good="design.item_code"
					/>
					<div v-if="design.with_operations && !readOnly" class="flex gap-2">
						<Button
							icon-left="lucide-plus"
							:label="__('Add Operation')"
							@click="host.addOperation(0)"
						/>
						<Button
							icon-left="lucide-route"
							:label="__('Add Routing')"
							@click="host.addRouting(0)"
						/>
					</div>
				</template>
			</section>
		</component>
	</div>
</template>
