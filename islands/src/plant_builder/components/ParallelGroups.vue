<script setup>
import { computed } from "vue";
import { __ } from "../lib/api";
import { num } from "../lib/format";

const props = defineProps({ stages: Array, stacked: Boolean });

const groups = computed(() =>
	props.stages.reduce((groups, stage, index) => {
		const last = groups.at(-1);
		if (last && num(stage.is_parallel)) last.push({ stage, index });
		else groups.push([{ stage, index }]);
		return groups;
	}, [])
);
</script>

<template>
	<div
		v-for="group in groups"
		:key="group[0].stage.operation_id || group[0].index"
		:class="group.length > 1 && 'space-y-2 rounded-5 border border-dashed border-outline-gray-3 p-2'"
	>
		<p v-if="group.length > 1" class="flex items-center gap-1.5 px-1 text-sm text-ink-gray-6">
			<span class="lucide-split size-4 shrink-0 rotate-90" aria-hidden="true" />
			{{
				__(
					"These operations run at the same time. The next operation starts when all of them finish."
				)
			}}
		</p>
		<div
			:class="
				stacked
					? 'space-y-2'
					: 'grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(min(100%,30rem),1fr))]'
			"
		>
			<template v-for="{ stage, index } in group" :key="stage.operation_id || index">
				<slot :stage="stage" :index="index" />
			</template>
		</div>
	</div>
</template>
