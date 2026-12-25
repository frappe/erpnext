<script setup>
import { computed, onBeforeUnmount, ref, watch } from "vue";

import { useTasks } from "../lib/context.js";
import TaskRow from "./TaskRow.vue";

// Rows drawn in batches as the list nears its end, so thousands of tasks stay fast.
const props = defineProps({
	tasks: { type: Array, required: true },
	columns: { type: Array, required: true },
	indent: { type: Number, default: 0 },
	// task name to nesting depth, for subtasks under a nested parent task
	depths: { type: Map, default: null },
	// changes for a new set of rows, not for an edit
	view_key: { type: String, default: "" },
	first: { type: Number, default: 60 },
});

const BATCH = 200;
const DEPTH_INDENT = 22;
const shown = ref(props.first);
watch(
	() => props.view_key,
	() => (shown.value = props.first)
);
// a new task further down is drawn, so it can be scrolled to
const tasks_context = useTasks();
watch(
	() => props.tasks.findIndex((task) => task.name === tasks_context.reveal.value),
	(index) => index >= shown.value && (shown.value = index + 1)
);
const visible = computed(() => props.tasks.slice(0, shown.value));
const more = computed(() => shown.value < props.tasks.length);

// draws the next batch when this marker nears the screen
const marker = ref(null);
let observer = null;
watch(marker, (element) => {
	observer?.disconnect();
	if (!element) return;
	observer = new IntersectionObserver(([entry]) => entry.isIntersecting && (shown.value += BATCH), {
		rootMargin: "800px 0px",
	});
	observer.observe(element);
});
onBeforeUnmount(() => observer?.disconnect());
</script>

<template>
	<TaskRow
		v-for="task in visible"
		:key="task.name"
		:task="task"
		:columns="columns"
		:indent="indent + (depths?.get(task.name) || 0) * DEPTH_INDENT"
	/>
	<div v-if="more" ref="marker" class="h-px" aria-hidden="true" />
</template>
