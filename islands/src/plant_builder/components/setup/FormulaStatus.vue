<script setup>
import { Badge, Button, Popover, Tooltip } from "frappe-ui";
import { __ } from "../../lib/api";

defineProps({ problems: Array, summary: String });
</script>

<template>
	<Popover v-if="problems?.length" side="bottom" align="start">
		<template #trigger>
			<Button
				size="sm"
				theme="red"
				icon-left="lucide-triangle-alert"
				:label="problems.length === 1 ? __('1 problem') : __('{0} problems', [problems.length])"
			/>
		</template>
		<div class="w-96 space-y-1 p-3">
			<p class="text-base font-medium text-ink-gray-8">{{ __("Fix these before creating BOMs") }}</p>
			<ul class="list-disc space-y-0.5 pl-4 text-p-sm text-ink-gray-7">
				<li v-for="problem in problems" :key="problem">{{ problem }}</li>
			</ul>
		</div>
	</Popover>
	<Tooltip v-else-if="summary" :text="summary">
		<Badge theme="green" :label="__('Balanced')">
			<template #prefix>
				<span class="lucide-circle-check size-3" aria-hidden="true" />
			</template>
		</Badge>
	</Tooltip>
</template>
