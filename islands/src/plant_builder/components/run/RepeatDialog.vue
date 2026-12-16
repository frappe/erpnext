<script setup>
import { computed, inject, ref, watch } from "vue";
import { Button, Checkbox, Dialog } from "frappe-ui";
import Link from "@framework/ui/components/Link/Link.vue";
import { __, call, openForm, setRoute } from "../../lib/api";
import { fmt } from "../../lib/format";

const open = defineModel("open", { type: Boolean, default: false });
const run = inject("run");
const order = computed(() => run.state.value.work_order);

const skipTransfer = ref(false);
const wipWarehouse = ref(null);
const fgWarehouse = ref(null);
const busy = ref(false);

watch(open, (value) => {
	if (!value) return;
	skipTransfer.value = !!order.value.skip_transfer;
	wipWarehouse.value = order.value.wip_warehouse || null;
	fgWarehouse.value = order.value.fg_warehouse || null;
});

const needsWipWarehouse = computed(() => !skipTransfer.value || !!order.value.from_wip_warehouse);
const needsFgWarehouse = computed(() => !order.value.track_semi_finished_goods);
const isReady = computed(
	() => (!needsWipWarehouse.value || wipWarehouse.value) && (!needsFgWarehouse.value || fgWarehouse.value)
);
const filters = computed(() => ({ company: order.value.company, is_group: 0 }));

async function repeat(openFullForm) {
	busy.value = true;
	try {
		const name = await call("repeat_work_order", {
			work_order: order.value.name,
			skip_transfer: skipTransfer.value ? 1 : 0,
			wip_warehouse: wipWarehouse.value,
			fg_warehouse: fgWarehouse.value,
		});
		open.value = false;
		if (openFullForm) openForm("Work Order", name);
		else setRoute("run", name);
	} finally {
		busy.value = false;
	}
}
</script>

<template>
	<Dialog v-model:open="open" :title="__('Run Another Batch')">
		<div class="space-y-4">
			<p class="text-p-sm text-ink-gray-6">
				{{
					__("A new Work Order for {0} {1} {2}. You can change the quantity in Plan the Batch.", [
						fmt(order.qty),
						order.stock_uom,
						order.item_name,
					])
				}}
			</p>
			<Checkbox v-model="skipTransfer" :label="__('Skip Material Transfer to WIP Warehouse')" />
			<Link
				v-model="wipWarehouse"
				doctype="Warehouse"
				:label="__('Work-in-Progress Warehouse')"
				:filters="filters"
				:required="needsWipWarehouse"
			/>
			<Link
				v-model="fgWarehouse"
				doctype="Warehouse"
				:label="__('Target Warehouse')"
				:filters="filters"
				:required="needsFgWarehouse"
			/>
		</div>
		<template #actions>
			<div class="flex items-center gap-2">
				<Button :label="__('Open Full Form')" :loading="busy" @click="repeat(true)" />
				<Button
					variant="solid"
					class="ml-auto"
					:label="__('Create Work Order')"
					:disabled="!isReady"
					:loading="busy"
					@click="repeat(false)"
				/>
			</div>
		</template>
	</Dialog>
</template>
