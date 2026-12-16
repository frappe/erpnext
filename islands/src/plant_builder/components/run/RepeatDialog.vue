<script setup>
import { computed, inject, ref, watch } from "vue";
import { Button, Checkbox, Dialog, TextInput } from "frappe-ui";
import Link from "@framework/ui/components/Link/Link.vue";
import { __, call, openForm, setRoute } from "../../lib/api";
import { num, plural } from "../../lib/format";

const open = defineModel("open", { type: Boolean, default: false });
const run = inject("run");
const order = computed(() => run.state.value.work_order);

const qty = ref(0);
const skipTransfer = ref(false);
const wipWarehouse = ref(null);
const fgWarehouse = ref(null);
const busy = ref(false);

watch(open, (value) => {
	if (!value) return;
	qty.value = order.value.qty;
	skipTransfer.value = !!order.value.skip_transfer;
	wipWarehouse.value = order.value.wip_warehouse || null;
	fgWarehouse.value = order.value.fg_warehouse || null;
});

const needsWipWarehouse = computed(() => !skipTransfer.value || !!order.value.from_wip_warehouse);
const needsFgWarehouse = computed(() => !order.value.track_semi_finished_goods);
const isReady = computed(
	() =>
		num(qty.value) > 0 &&
		(!needsWipWarehouse.value || wipWarehouse.value) &&
		(!needsFgWarehouse.value || fgWarehouse.value)
);
const filters = computed(() => ({ company: order.value.company, is_group: 0 }));

async function repeat(openFullForm) {
	busy.value = true;
	try {
		const name = await call("repeat_work_order", {
			work_order: order.value.name,
			qty: num(qty.value),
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
				{{ __("A new Work Order for {0}.", [order.item_name]) }}
			</p>
			<TextInput
				v-model="qty"
				type="number"
				:label="__('{0} to Make', [plural(order.stock_uom)])"
				:error="num(qty) > 0 ? '' : __('Enter a quantity above 0')"
			/>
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
