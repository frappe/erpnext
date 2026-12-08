<script setup>
import { ListGroup } from "frappe-ui/list";

// A list group whose label folds its rows.
defineProps({
	label: { type: String, required: true },
	// hover text; the label by default
	title: { type: String, default: null },
	count: { type: Number, default: null },
	expanded: { type: Boolean, default: true },
});
const emit = defineEmits(["toggle"]);
</script>

<template>
	<ListGroup :label="label">
		<template #label>
			<div class="flex min-w-0 flex-1 items-center gap-4">
				<button
					type="button"
					class="flex min-w-0 items-center gap-1.5 rounded-4 text-left focus-visible:focus-ring"
					:aria-expanded="expanded"
					:title="title || label"
					@click="emit('toggle')"
				>
					<span
						:class="expanded ? 'lucide-chevron-down' : 'lucide-chevron-right'"
						class="size-3.5 shrink-0 text-ink-gray-5"
						aria-hidden="true"
					/>
					<span class="truncate text-base font-medium text-ink-gray-8">{{ label }}</span>
					<span v-if="count !== null" class="text-sm tabular-nums text-ink-gray-5">{{
						count
					}}</span>
				</button>
				<slot name="meta" />
				<span class="ms-auto flex items-center gap-2">
					<slot name="end" />
				</span>
			</div>
		</template>
		<slot v-if="expanded" />
	</ListGroup>
</template>
