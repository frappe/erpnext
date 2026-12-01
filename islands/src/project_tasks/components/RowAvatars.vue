<script setup>
import { computed } from "vue";
import { Avatar } from "frappe-ui";

import { avatarTheme } from "../../project_overview/colors.js";
import { person } from "../../project_overview/host.js";

// Up to three avatars, else two and "+N". No tooltips: names are on the row's button.
const props = defineProps({
	users: { type: Array, required: true },
});

const MAX = 2;
const people = computed(() => props.users.map(person));
// show a fourth person rather than "+1"
const shown = computed(() => (people.value.length <= MAX + 1 ? people.value : people.value.slice(0, MAX)));
const hidden = computed(() => people.value.length - shown.value.length);
</script>

<template>
	<span class="flex items-center -space-x-1" aria-hidden="true">
		<span v-for="item in shown" :key="item.user" class="rounded-full ring-2 ring-[var(--surface-base)]">
			<Avatar
				size="sm"
				:label="item.fullname"
				:image="item.image"
				:theme="avatarTheme(item.fullname)"
			/>
		</span>
		<span
			v-if="hidden"
			class="flex size-5 items-center justify-center rounded-full bg-surface-gray-2 text-[10px] font-medium text-ink-gray-6 ring-2 ring-[var(--surface-base)]"
		>
			+{{ hidden }}
		</span>
	</span>
</template>
