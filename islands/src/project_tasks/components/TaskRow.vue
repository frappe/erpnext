<script setup>
import { computed, nextTick, ref, watch } from "vue";
import { Button } from "frappe-ui";
import { ListCell, ListRow } from "frappe-ui/list";

import { long_date, short_date } from "../lib/dates.js";
import { useTasks } from "../lib/context.js";
import { is_done, takes_subtasks } from "../lib/tasks.js";
import AssigneeChip from "./AssigneeChip.vue";
import DueCell from "./DueCell.vue";
import PriorityChip from "./PriorityChip.vue";
import StatusChip from "./StatusChip.vue";

const props = defineProps({
	task: { type: Object, required: true },
	columns: { type: Array, required: true },
	// lines titles up with a group's label
	indent: { type: Number, default: 0 },
});

const __ = window.__;
const tasks = useTasks();
const open = computed(() => !is_done(props.task));
const progress = computed(() => Math.round(props.task.progress || 0));
const subtasks = computed(() => props.task.is_group && tasks.subtask_counts.value.get(props.task.name));
const fresh = computed(() => tasks.fresh.value.has(props.task.name));

// clear of the page's sticky header and the alert along the bottom
const REVEAL_MARGIN = 120;
const row = ref(null);
watch(
	() => tasks.reveal.value === props.task.name,
	(reveal) =>
		reveal &&
		nextTick(() => {
			const element = row.value?.$el;
			const { top, bottom } = element?.getBoundingClientRect() || {};
			if (!element || (top >= REVEAL_MARGIN && bottom <= window.innerHeight - REVEAL_MARGIN)) return;
			element.scrollIntoView({ block: "center", behavior: "smooth" });
		}),
	{ immediate: true }
);
// a subtask is saved into its parent's Depends On, so the parent must be editable
const can_add_subtask = computed(
	() => tasks.can_create.value && props.task.can_write && takes_subtasks(props.task)
);
</script>

<template>
	<!-- A button stretched over the row opens the task; controls sit above it with `relative`.
	     It also takes the hover over the name, so it carries the title. `data-interactive` is
	     what frappe-ui sets on a clickable row: the lines around it hide on hover. -->
	<ListRow
		ref="row"
		:value="task.name"
		data-interactive
		class="group/row rounded-4 transition-colors duration-700"
		:class="fresh ? 'bg-surface-gray-2' : 'hover:bg-surface-gray-1'"
	>
		<button
			type="button"
			class="absolute inset-0 rounded-4 focus-visible:focus-ring"
			:aria-label="__('Open {0}', [task.subject || task.name])"
			:title="task.subject ? `${task.subject} · ${task.name}` : task.name"
			@click="tasks.send('tasks-open-task', { name: task.name })"
		/>
		<template v-for="column in columns" :key="column.field">
			<ListCell v-if="column.field === 'subject'">
				<span
					class="truncate text-base text-ink-gray-8"
					:class="task.is_group && 'font-medium'"
					:style="indent ? { paddingInlineStart: `${indent}px` } : null"
				>
					{{ task.subject }}
				</span>
				<span
					v-if="subtasks?.total"
					class="ms-2 shrink-0 text-sm tabular-nums text-ink-gray-5"
					:title="__('{0} of {1} subtasks done', [subtasks.done, subtasks.total])"
				>
					{{ subtasks.done }}/{{ subtasks.total }}
				</span>
				<!-- shows on hover where there is one -->
				<Button
					v-if="can_add_subtask"
					variant="ghost"
					size="sm"
					icon="lucide-plus"
					class="relative ms-auto shrink-0 [@media(hover:hover)]:opacity-0 [@media(hover:hover)]:focus-visible:opacity-100 [@media(hover:hover)]:group-hover/row:opacity-100"
					:aria-label="__('Add subtask to {0}', [task.subject || task.name])"
					:title="__('Add subtask')"
					@click="tasks.send('tasks-new-task', { parent_task: task.name })"
				/>
			</ListCell>

			<ListCell v-else-if="column.field === 'status'">
				<StatusChip :task="task" />
			</ListCell>

			<ListCell v-else-if="column.field === 'priority'">
				<PriorityChip :task="task" />
			</ListCell>

			<ListCell v-else-if="column.field === 'exp_start_date'">
				<span
					v-if="task.exp_start_date"
					class="relative whitespace-nowrap text-base tabular-nums text-ink-gray-7"
					:title="long_date(task.exp_start_date)"
				>
					{{ short_date(task.exp_start_date) }}
				</span>
			</ListCell>

			<ListCell v-else-if="column.field === 'exp_end_date'">
				<DueCell :date="task.exp_end_date" :open="open" />
			</ListCell>

			<ListCell v-else-if="column.field === 'progress'" class="justify-end">
				<span class="text-base tabular-nums text-ink-gray-7">{{ progress }}%</span>
			</ListCell>

			<ListCell v-else-if="column.field === 'assigned_to'" class="pl-4">
				<AssigneeChip :task="task" />
			</ListCell>
		</template>
	</ListRow>
</template>
