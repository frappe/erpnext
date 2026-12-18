<script setup>
import { computed, onMounted, provide, ref, watch } from "vue";
import LoadFailed from "../components/LoadFailed.vue";
import FormulaStatus from "../components/setup/FormulaStatus.vue";
import StagesSection from "../components/setup/StagesSection.vue";
import { __, call } from "../lib/api";
import { READ_ONLY, SKIPS_SEMI_FINISHED_GOODS } from "../lib/plant";
import { designRows, fromDesign, rowsKey, toDesign } from "../lib/design";
import { fmt, num } from "../lib/format";
import { useLoad } from "../lib/load";

const props = defineProps({ design: Object, readOnly: Boolean });
const emit = defineEmits(["change", "outputs"]);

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
	if (!readOnly.value) emit("outputs", result.outputs);
	const balance = doc.value.materials.find((row) => row.is_balance_item);
	if (balance && result.balance_qty !== null && Math.abs(num(balance.qty) - result.balance_qty) > 0.0005) {
		balance.qty = result.balance_qty;
	}
}

const problems = computed(() => data.value.problems);
const summary = computed(() => {
	const weight = num(data.value.item?.weight_per_unit) * num(props.design.qty);
	if (!problems.value || !weight) return "";
	return __("The formula makes {0} {1} for {2} {3}.", [
		fmt(weight),
		data.value.item?.weight_uom || "",
		fmt(num(props.design.qty)),
		data.value.item?.stock_uom || "",
	]);
});
</script>

<template>
	<LoadFailed v-if="failed" @retry="loadCatalog" />
	<StagesSection
		v-else-if="doc"
		class="pb-5"
		:doc="doc"
		:machines="data.machines"
		:outputs="data.outputs"
		:data="data"
	>
		<template #status>
			<FormulaStatus :problems="problems" :summary="summary" />
		</template>
	</StagesSection>
</template>
