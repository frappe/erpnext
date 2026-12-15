<script setup>
import { computed, ref, watch } from "vue";
import { Avatar, MultiSelect } from "frappe-ui";

import { avatarTheme } from "../../project_overview/colors.js";
import { person } from "../../project_overview/host.js";
import { change_assignees, search_users } from "../lib/api.js";
import { useTasks } from "../lib/context.js";
import AssigneeStack from "../../project_overview/components/AssigneeStack.vue";

const props = defineProps({
	task: { type: Object, required: true },
});

// built on first click, so a long list stays fast
const active = ref(false);
const open = ref(false);
function activate() {
	active.value = true;
	open.value = true;
}

const __ = window.__;
const tasks = useTasks();
const me = window.frappe?.session?.user;

const assigned = computed(() => props.task.assigned_to || []);
// as in desk: removing someone else needs write access
const can_remove = (user) => user === me || props.task.can_write;

// search results, with their names
const query = ref("");
const found = ref([]);
const searching = ref(false);
let search_seq = 0;
let search_timer = null;
watch(query, (text) => {
	// any change, clearing included, makes a search still on its way stale
	const seq = ++search_seq;
	clearTimeout(search_timer);
	if (!text.trim()) {
		found.value = [];
		searching.value = false;
		return;
	}
	searching.value = true;
	search_timer = setTimeout(async () => {
		const results = await search_users(text.trim());
		if (seq !== search_seq) return;
		found.value = results || [];
		searching.value = false;
	}, 200);
});
const on_open = (open) => open && (query.value = "");

function option(user, label) {
	const who = person(user);
	return {
		label: label || who.fullname,
		value: user,
		image: who.image,
		disabled: assigned.value.includes(user) && !can_remove(user),
	};
}

// people on this project first, then other search results
const options = computed(() => {
	const text = query.value.trim().toLowerCase();
	const on_project = [...new Set([...assigned.value, ...tasks.people.value])]
		.map((user) => option(user))
		.filter((item) => !text || item.label.toLowerCase().includes(text) || item.value.includes(text));
	const known = new Set(on_project.map((item) => item.value));
	const others = found.value
		.filter((result) => !known.has(result.value) && !assigned.value.includes(result.value))
		.map((result) => option(result.value, result.label || result.description));
	return [
		{ group: __("On this project"), options: on_project },
		...(others.length ? [{ group: __("Others"), options: others }] : []),
	];
});

function update(values) {
	const { task } = props;
	const add = values.filter((user) => !assigned.value.includes(user));
	const remove = assigned.value.filter((user) => !values.includes(user) && can_remove(user));
	if (!add.length && !remove.length) return;
	const next = [...assigned.value.filter((user) => !remove.includes(user)), ...add];
	tasks.edit(task, { assigned_to: next }, () =>
		change_assignees(task, add, remove).then((assigned_to) => ({ assigned_to }))
	);
}

const label = computed(() =>
	assigned.value.length
		? __("Assigned to {0}", [assigned.value.map((user) => person(user).fullname).join(", ")])
		: __("Assign")
);
</script>

<template>
	<MultiSelect
		v-if="active"
		v-model:open="open"
		v-model:query="query"
		:model-value="assigned"
		:options="options"
		:filterable="false"
		:loading="searching"
		:placeholder="__('Assign')"
		@update:model-value="update"
		@update:open="on_open"
	>
		<template #trigger>
			<button
				type="button"
				class="group/assign relative flex items-center gap-1 rounded-full"
				:aria-label="label"
				:title="label"
			>
				<AssigneeStack v-if="assigned.length" :users="assigned" :max="2" plain />
				<span
					class="flex size-5 items-center justify-center rounded-full bg-surface-gray-2 text-ink-gray-7 transition-colors group-hover/assign:bg-surface-gray-3"
					aria-hidden="true"
				>
					<span class="lucide-plus size-3" />
				</span>
			</button>
		</template>
		<template #item-prefix="{ item }">
			<Avatar size="xs" :label="item.label" :image="item.image" :theme="avatarTheme(item.label)" />
		</template>
		<!-- no Clear all / Select all -->
		<template #footer><span /></template>
	</MultiSelect>
	<button
		v-else
		type="button"
		class="group/assign relative flex items-center gap-1 rounded-full"
		:aria-label="label"
		:title="label"
		aria-haspopup="listbox"
		@click="activate"
	>
		<AssigneeStack v-if="assigned.length" :users="assigned" :max="2" plain />
		<span
			class="flex size-5 items-center justify-center rounded-full bg-surface-gray-2 text-ink-gray-7 transition-colors group-hover/assign:bg-surface-gray-3"
			aria-hidden="true"
		>
			<span class="lucide-plus size-3" />
		</span>
	</button>
</template>
