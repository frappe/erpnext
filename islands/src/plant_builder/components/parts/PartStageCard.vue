<script setup>
import { computed, inject, ref } from "vue";
import { Button, FormLabel, Switch, TextInput, Tooltip } from "frappe-ui";
import DeskControl from "../DeskControl.vue";
import PartRows from "./PartRows.vue";
import { __ } from "../../lib/api";
import { num } from "../../lib/format";
import { READ_ONLY } from "../../lib/plant";
import { moveStage, removeStage } from "../../lib/parts";

const props = defineProps({
	doc: Object,
	stage: Object,
	index: Number,
	count: Number,
	parts: Array,
	stageOptions: Array,
	skipsSemiFinishedGoods: Boolean,
	host: Object,
	currency: String,
});
const emit = defineEmits(["open", "level"]);
const readOnly = inject(READ_ONLY, ref(false));

const isLast = computed(() => props.index === props.count - 1);
const makesItem = computed(() => !props.skipsSemiFinishedGoods || isLast.value);
const setSubcontracted = (value) =>
	Object.assign(props.stage, {
		is_subcontracted: value ? 1 : 0,
		service_item: value ? props.stage.service_item : "",
	});
</script>

<template>
	<div class="rounded-5 border border-outline-gray-2 bg-surface-base">
		<div class="flex h-12 items-center gap-2 border-b border-outline-gray-1 px-3">
			<span
				class="flex size-6 shrink-0 items-center justify-center rounded-full border border-outline-gray-3 text-xs tabular-nums text-ink-gray-6"
			>
				{{ index + 1 }}
			</span>
			<p class="min-w-0 flex-1 truncate text-base font-medium text-ink-gray-8">
				{{ stage.operation || __("New Operation") }}
			</p>
			<span v-if="stage.is_subcontracted" class="text-xs text-ink-gray-5">{{
				__("Subcontracted")
			}}</span>
			<template v-if="!readOnly">
				<Tooltip :text="__('Move Up')">
					<Button
						variant="ghost"
						size="sm"
						icon="lucide-arrow-up"
						:disabled="!index"
						@click="moveStage(doc, stage, -1)"
					/>
				</Tooltip>
				<Tooltip :text="__('Move Down')">
					<Button
						variant="ghost"
						size="sm"
						icon="lucide-arrow-down"
						:disabled="isLast"
						@click="moveStage(doc, stage, 1)"
					/>
				</Tooltip>
				<Tooltip :text="__('Remove Operation')">
					<Button
						variant="ghost"
						size="sm"
						icon="lucide-trash-2"
						@click="removeStage(doc, stage)"
					/>
				</Tooltip>
			</template>
		</div>
		<div class="space-y-3 p-3">
			<div class="grid grid-cols-4 gap-3">
				<DeskControl v-model="stage.operation" options="Operation" :label="__('Operation')" />
				<DeskControl
					v-model="stage.workstation_type"
					options="Workstation Type"
					:label="__('Workstation Type')"
				/>
				<DeskControl
					v-model="stage.workstation"
					options="Workstation"
					:label="__('Workstation')"
					:filters="stage.workstation_type ? { workstation_type: stage.workstation_type } : {}"
				/>
				<TextInput
					:model-value="stage.time_in_mins"
					type="number"
					variant="outline"
					:label="__('Minutes')"
					:disabled="readOnly"
					@update:model-value="stage.time_in_mins = num($event)"
				/>
			</div>
			<div v-if="makesItem" class="grid grid-cols-3 gap-3">
				<DeskControl
					v-if="!isLast"
					v-model="stage.output_item"
					options="Item"
					:label="__('Semi-finished Good')"
					:filters="{ is_stock_item: 1, disabled: 0 }"
				/>
				<div class="space-y-1.5">
					<FormLabel :label="__('Subcontracted')" />
					<div class="flex h-7 items-center">
						<Switch
							:model-value="!!stage.is_subcontracted"
							:disabled="readOnly"
							@update:model-value="setSubcontracted"
						/>
					</div>
				</div>
				<DeskControl
					v-if="stage.is_subcontracted"
					v-model="stage.service_item"
					options="Item"
					:label="__('Service Item')"
					:filters="{ is_stock_item: 0, disabled: 0 }"
				/>
			</div>
			<PartRows
				:doc="doc"
				:parts="parts"
				:node-id="num(stage.bom_node_id)"
				:operation-id="num(stage.operation_id)"
				:stage-options="stageOptions"
				with-operations
				:host="host"
				:currency="currency"
				@open="emit('open', $event)"
				@level="emit('level', $event)"
			/>
		</div>
	</div>
</template>
