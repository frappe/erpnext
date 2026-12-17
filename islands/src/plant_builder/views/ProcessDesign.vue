<script setup>
import { computed, onMounted, provide, ref, watch } from "vue";
import { TextInput } from "frappe-ui";
import LoadFailed from "../components/LoadFailed.vue";
import StagesSection from "../components/setup/StagesSection.vue";
import SecondaryItems from "../components/SecondaryItems.vue";
import { __, call } from "../lib/api";
import { READ_ONLY, SKIPS_SEMI_FINISHED_GOODS } from "../lib/plant";
import { designRows, fromDesign, rowsKey, toDesign } from "../lib/design";
import { fmt, num } from "../lib/format";
import { useLoad } from "../lib/load";

const props = defineProps({ design: Object, readOnly: Boolean });
const emit = defineEmits(["change", "update"]);

const HEADER_FIELDS = [
	"design_name",
	"item_code",
	"qty",
	"raw_material_warehouse",
	"skip_semi_finished_goods",
];

const catalog = ref(null);
const doc = ref(null);
const data = ref({ machines: {}, item: null, weight_factors: {}, outputs: {}, items: {} });
const readOnly = computed(() => props.readOnly);
provide(READ_ONLY, readOnly);
provide(
	SKIPS_SEMI_FINISHED_GOODS,
	computed(() => Boolean(props.design?.skip_semi_finished_goods))
);

let emittedKey = null;
let checkTimer = null;

const typeModels = computed(() =>
	Object.fromEntries((catalog.value || []).map((type) => [type.name, type.machine_model]))
);
const header = (design) => HEADER_FIELDS.map((field) => design[field] ?? "").join("|");

function load() {
	doc.value = fromDesign(props.design, typeModels.value);
	emittedKey = rowsKey(toDesign(doc.value));
}

const { failed, load: loadCatalog } = useLoad(async () => {
	catalog.value = (await call("get_machine_catalog")).workstation_types;
	load();
	check();
});

onMounted(loadCatalog);

watch(
	() => [rowsKey(designRows(props.design)), header(props.design)],
	([incoming], [, before]) => {
		if (doc.value && (incoming !== emittedKey || header(props.design) !== before)) load();
		scheduleCheck();
	}
);

watch(
	doc,
	(value) => {
		const key = value && rowsKey(toDesign(value));
		if (!value || key === emittedKey || readOnly.value) return;
		emittedKey = key;
		emit("change", toDesign(value));
		scheduleCheck();
	},
	{ deep: true }
);

function scheduleCheck() {
	clearTimeout(checkTimer);
	checkTimer = setTimeout(check, 600);
}

async function check() {
	if (!doc.value) return;
	const values = Object.fromEntries(HEADER_FIELDS.map((field) => [field, props.design[field]]));
	const result = await call("check_design", {
		doc: { ...values, ...toDesign(doc.value) },
	});
	data.value = result;
	const balance = doc.value.materials.find((row) => row.is_balance_item);
	if (balance && result.balance_qty !== null && Math.abs(num(balance.qty) - result.balance_qty) > 0.0005) {
		balance.qty = result.balance_qty;
	}
}

const weightLost = computed(() =>
	Object.values(data.value.weight_losses || {}).reduce((total, loss) => total + num(loss), 0)
);

const problems = computed(() => data.value.problems);
const batchWeight = computed(() => num(data.value.item?.weight_per_unit) * num(props.design.qty));

const batchKey = ref(0);
function setBatchSize(value) {
	if (num(value) > 0) emit("update", { qty: num(value) });
}
function restoreBatchSize(event) {
	if (num(event.target.value) <= 0) batchKey.value++;
}
</script>

<template>
	<LoadFailed v-if="failed" @retry="loadCatalog" />
	<fieldset v-else-if="doc" :disabled="readOnly" class="m-0 min-w-0 space-y-8 border-0 p-5">
		<div class="grid max-w-xl grid-cols-2 gap-3">
			<TextInput
				:key="batchKey"
				:model-value="design.qty"
				type="number"
				variant="outline"
				:label="__('Finished Good Quantity')"
				:disabled="readOnly"
				:debounce="500"
				@update:model-value="setBatchSize"
				@blur="restoreBatchSize"
			>
				<template v-if="data.item?.stock_uom" #suffix>
					<span class="text-xs text-ink-gray-5">{{ data.item.stock_uom }}</span>
				</template>
			</TextInput>
			<TextInput
				:model-value="design.formula_tolerance"
				type="number"
				variant="outline"
				:label="__('Formula Tolerance (%)')"
				:disabled="readOnly"
				:debounce="500"
				@update:model-value="emit('update', { formula_tolerance: num($event) })"
			/>
		</div>
		<div
			v-if="problems?.length"
			class="flex gap-2 rounded-5 border border-outline-red-2 bg-surface-red-1 px-3 py-2.5"
		>
			<span class="lucide-triangle-alert mt-0.5 size-4 shrink-0 text-ink-red-5" aria-hidden="true" />
			<div class="min-w-0 space-y-1">
				<p class="text-base font-medium text-ink-gray-8">
					{{ __("Fix these before creating BOMs") }}
				</p>
				<ul class="list-disc space-y-0.5 pl-4 text-p-sm text-ink-gray-7">
					<li v-for="problem in problems" :key="problem">{{ problem }}</li>
				</ul>
			</div>
		</div>
		<div
			v-else-if="problems && batchWeight"
			class="flex items-center gap-2 rounded-5 border border-outline-green-2 bg-surface-green-2 px-3 py-2.5"
		>
			<span class="lucide-circle-check size-4 shrink-0 text-ink-green-5" aria-hidden="true" />
			<p class="text-base text-ink-gray-8">
				{{
					__("The formula balances. It makes {0} {1} for {2} {3}.", [
						fmt(batchWeight),
						data.item?.weight_uom || "",
						fmt(num(design.qty)),
						data.item?.stock_uom || "",
					])
				}}
			</p>
		</div>
		<StagesSection :doc="doc" :machines="data.machines" :outputs="data.outputs" :data="data" />
		<p v-if="weightLost && data.formula_weight" class="text-p-sm text-ink-gray-5">
			{{
				__("The operations lose {0} {1} of the {2} {1} charged per batch ({3}%).", [
					fmt(weightLost),
					data.item?.weight_uom || "",
					fmt(data.formula_weight),
					fmt((weightLost / data.formula_weight) * 100),
				])
			}}
		</p>
		<SecondaryItems
			:rows="doc.secondary_items"
			:quantity-label="__('Quantity per Batch')"
			:currency="design.currency"
		/>
	</fieldset>
</template>
