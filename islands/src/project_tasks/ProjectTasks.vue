<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { Skeleton } from "frappe-ui";
import { List } from "frappe-ui/list";

import AssigneeStack from "../project_overview/components/AssigneeStack.vue";
import EmptyState from "../project_overview/components/EmptyState.vue";
import PhaseMeta from "./components/PhaseMeta.vue";
import TaskGroup from "./components/TaskGroup.vue";
import TaskListHeader from "./components/TaskListHeader.vue";
import TaskRows from "./components/TaskRows.vue";
import { grid, visible_columns } from "./lib/columns.js";
import { DEFAULT_SORT, matches_search, next_sort, sorter } from "./lib/tasks.js";
import { create_host_events } from "./host.js";
import { provideTasks, useTaskEdits } from "./lib/context.js";
import {
	FOLDED_STATUSES,
	finished_phases,
	is_group_parent,
	parent_groups,
	status_groups,
	subtask_counts,
} from "./lib/groups.js";

const props = defineProps({
	doctype: { type: String, default: "Project" },
	name: { type: String, default: null },
	doc: { type: Object, default: () => ({}) },
	is_new: { type: Boolean, default: false },
	read_only: { type: Boolean, default: false },
	// from the form's Tasks tab
	tasks: { type: Object, default: null },
	failed: { type: Boolean, default: false },
	search: { type: String, default: "" },
	// "none", "status" or "parent"
	group_by: { type: String, default: "none" },
});

const __ = window.__;
const element = ref(null);
const send = create_host_events(element);

// the island stays mounted when another Project opens
const data = computed(() => (props.tasks?.project === props.name ? props.tasks : null));
const loading = computed(() => !props.failed && !data.value);

const { view, edit } = useTaskEdits(() => props.tasks, send);

// every task, with unsaved edits applied
const all = computed(() => (data.value ? data.value.tasks.map(view) : []));

// tasks new since the last load, such as ones just created, stand out for a moment
const FRESH_FOR = 3000;
const fresh = ref(new Set());
let fresh_timer;
watch(data, (next, previous) => {
	if (!next || !previous || next.project !== previous.project) return;
	const known = new Set(previous.tasks.map((task) => task.name));
	const added = next.tasks.filter((task) => !known.has(task.name)).map((task) => task.name);
	if (!added.length) return;
	fresh.value = new Set(added);
	clearTimeout(fresh_timer);
	fresh_timer = setTimeout(() => (fresh.value = new Set()), FRESH_FOR);
});
onBeforeUnmount(() => clearTimeout(fresh_timer));

// for the rows' chips: editable fields, their options, and people offered first in the picker
provideTasks({
	send,
	edit,
	editable: computed(() => data.value?.editable || []),
	can_create: computed(() => Boolean(data.value?.can_create)),
	options: computed(() => data.value?.options || {}),
	people: computed(() => [...new Set((data.value?.tasks || []).flatMap((task) => task.assigned_to || []))]),
	// done/total on parent task rows, where the list is grouped
	subtask_counts: computed(() => (props.group_by === "none" ? new Map() : subtask_counts(all.value))),
	fresh,
	reveal: computed(() => reveal.value),
});

// the list's width decides which columns show
const width = ref(1200);
let resize_observer;
onMounted(() => {
	resize_observer = new ResizeObserver(([entry]) => (width.value = entry.contentRect.width));
	resize_observer.observe(element.value);
});
onBeforeUnmount(() => resize_observer?.disconnect());

const columns = computed(() => visible_columns(data.value?.fields || [], width.value));
const list_columns = computed(() => grid(columns.value));

const sort = ref({ ...DEFAULT_SORT });
const sort_by = (field) => (sort.value = next_sort(sort.value, field));
// changes for a new set of rows, not for an edit
const view_key = computed(
	() => `${props.group_by}|${props.search}|${sort.value.field}|${sort.value.dir}|${props.name}`
);

const search_text = computed(() => props.search.trim().toLowerCase());
const searching = computed(() => Boolean(search_text.value));

// grouped by parent task, top-level parent tasks are group labels, not rows
const rows = computed(() => {
	if (!data.value) return [];
	return all.value
		.filter((task) => props.group_by !== "parent" || !is_group_parent(task))
		.sort(sorter(sort.value, data.value.options));
});
const work = computed(() => rows.value.filter((task) => matches_search(task, search_text.value)));

const groups = computed(() => {
	if (props.group_by === "status") return status_groups(work.value, data.value?.options.status);
	if (props.group_by === "parent") return parent_groups(all.value, rows.value, search_text.value);
	return [];
});
// grouped by parent task, a search can match a group but none of its rows
const no_match = computed(
	() => searching.value && (props.group_by === "parent" ? !groups.value.length : !work.value.length)
);

// the first new task on screen, scrolled into view
const reveal = computed(() => {
	if (!fresh.value.size) return null;
	const shown = groups.value.length ? groups.value.flatMap((group) => group.items) : work.value;
	return shown.find((task) => fresh.value.has(task.name))?.name || null;
});

// finished groups start folded, each time the grouping or the project changes
const folded = ref(new Set());
watch(
	// two sources, so reloading the same project keeps the folds
	[() => props.group_by, () => data.value?.project],
	() => {
		// ignoring any search
		folded.value = new Set(
			props.group_by === "parent"
				? finished_phases(parent_groups(all.value, rows.value))
				: FOLDED_STATUSES
		);
	},
	{ immediate: true }
);
// a group with a new task opens
watch(fresh, (names) => {
	const opened = groups.value.filter((group) => group.items.some((task) => names.has(task.name)));
	if (!opened.length) return;
	const next = new Set(folded.value);
	opened.forEach((group) => next.delete(group.key));
	folded.value = next;
});
// a search opens every group; folds made while searching last only for that search
const search_folded = ref(new Set());
watch(search_text, () => (search_folded.value = new Set()));
const is_open = (group) => !(searching.value ? search_folded : folded).value.has(group.key);
function toggle(group) {
	const set = searching.value ? search_folded : folded;
	const next = new Set(set.value);
	next.has(group.key) ? next.delete(group.key) : next.add(group.key);
	set.value = next;
}
</script>

<template>
	<div ref="element" class="flex flex-col gap-3 pb-8" :aria-busy="loading">
		<p v-if="is_new" class="text-base text-ink-gray-5">
			{{ __("Save the project first to add and view its tasks.") }}
		</p>

		<template v-else>
			<div v-if="loading" class="space-y-4 pt-2">
				<div v-for="i in 8" :key="i" class="flex items-center gap-6">
					<Skeleton class="h-4 flex-1 rounded-1" />
					<Skeleton class="h-4 w-20 rounded-1 max-lg:hidden" />
					<Skeleton class="h-4 w-16 rounded-1 max-lg:hidden" />
					<Skeleton class="h-4 w-24 rounded-1" />
				</div>
			</div>

			<EmptyState
				v-else-if="props.failed"
				icon="lucide-circle-alert"
				:title="__('Could not load tasks')"
			/>

			<EmptyState
				v-else-if="!data.tasks.length"
				icon="lucide-list-checks"
				:title="__('No tasks yet')"
				:actions="
					data.can_create
						? [
								{
									label: __('Add task'),
									icon: 'lucide-plus',
									onClick: () => send('tasks-new-task'),
								},
						  ]
						: []
				"
			/>

			<EmptyState
				v-else-if="no_match"
				icon="lucide-search-x"
				:title="__('No tasks match this search')"
				:actions="[{ label: __('Clear search'), onClick: () => send('tasks-clear-search') }]"
			/>

			<List
				v-else-if="groups.length"
				:columns="list_columns"
				:row-height="40"
				class="-mx-3 list-row-px-3"
			>
				<TaskListHeader :columns="columns" :sort="sort" @sort="sort_by" />
				<TaskGroup
					v-for="group in groups"
					:key="group.key"
					:label="group.label"
					:title="
						group.phase?.subject
							? `${group.phase.subject} · ${group.phase.name}`
							: group.phase?.name
					"
					:count="group.phase ? null : group.items.length"
					:expanded="is_open(group)"
					@toggle="toggle(group)"
				>
					<template v-if="group.phase" #meta>
						<PhaseMeta :phase="group.phase" :done="group.done" :total="group.total" />
					</template>
					<!-- people on the parent task's open tasks, while folded -->
					<template v-if="group.people?.length && !is_open(group)" #end>
						<span class="max-sm:hidden"><AssigneeStack :users="group.people" /></span>
					</template>
					<TaskRows
						:tasks="group.items"
						:depths="group.depths"
						:columns="columns"
						:indent="20"
						:view_key="view_key"
						:first="20"
					/>
				</TaskGroup>
			</List>

			<template v-else>
				<List :columns="list_columns" :row-height="40" class="-mx-3 list-row-px-3">
					<TaskListHeader :columns="columns" :sort="sort" @sort="sort_by" />
					<TaskRows :tasks="work" :columns="columns" :view_key="view_key" />
				</List>
			</template>
		</template>
	</div>
</template>
