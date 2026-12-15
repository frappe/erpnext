<script setup>
import { computed } from "vue";
import { vLoop } from "../../lib/motion";

const props = defineProps({
	kind: { type: String, required: true },
	x: Number,
	y: Number,
	z: { type: Number, default: 0 },
	r: Number,
	h: Number,
	rot: Number,
	tilt: Number,
	running: Boolean,
	small: Boolean,
	tone: { type: String, default: "bg-surface-gray-3 dark:bg-surface-gray-8" },
});

const DOT =
	"border border-outline-gray-3 bg-surface-gray-1 dark:border-outline-gray-5 dark:bg-surface-gray-7";
const BUBBLE_SPOTS = [
	[-24, -12],
	[16, -28],
	[28, 14],
	[-10, 26],
	[2, 0],
	[34, -8],
];

function bubbles() {
	const period = 909;
	const at = (scale, opacity, offset) => ({
		transform: `translateZ(${props.z + 1}px) scale(${scale})`,
		opacity,
		offset,
	});
	const keyframes = [at(0.21, 0.9, 0), at(0.86, 0.9, 0.85), at(0.86, 0, 0.86), at(1, 0, 1)];
	return BUBBLE_SPOTS.map(([dx, dy], i) => ({
		i,
		s: 14,
		left: props.x + dx - 7,
		top: props.y + dy - 7,
		transform: keyframes[0].transform,
		loop: { keyframes, duration: period, delay: -((i * 0.37) % 1) * period },
	}));
}

function fizz() {
	if (props.h < 12) return [];
	const period = 1667;
	const top = 6 + 0.9 * (props.h - 10);
	const at = (z, opacity, offset) => ({ transform: `translateZ(${z}px) rotateX(-90deg)`, opacity, offset });
	return Array.from({ length: 8 }, (_, i) => {
		const s = 3 + (i % 3) * 2;
		const dx = ((i * 37) % (props.r * 1.2)) - props.r * 0.6;
		return {
			i,
			s,
			left: props.x + dx - s / 2,
			top: props.y + props.r + 1,
			transform: "translateZ(6px) rotateX(-90deg)",
			loop: {
				keyframes: [at(6, 0.85, 0), at(top, 0.85, 0.9), at(top, 0, 0.91), at(props.h - 4, 0, 1)],
				duration: period,
				delay: -((i * 0.137) % 1) * period,
			},
		};
	});
}

function steam() {
	const period = 2222;
	const count = 5;
	const k = props.small ? 0.5 : 1;
	return Array.from({ length: count }, (_, i) => ({
		i,
		s: 16 * k,
		left: -8 * k,
		top: -8 * k,
		loop: {
			keyframes: [
				{ transform: "translate(0px, 0px) scale(1)", opacity: 0.6 },
				{
					transform: `translate(${Math.sin(i * 3) * 14 * k}px, ${-96 * k}px) scale(3.25)`,
					opacity: 0,
				},
			],
			duration: period,
			delay: -(i / count) * period,
		},
	}));
}

const particles = computed(() => (props.running ? { bubbles, fizz, steam }[props.kind]() : []));
const frame = computed(() => ({
	left: `${props.kind === "steam" ? props.x : 0}px`,
	top: `${props.kind === "steam" ? props.y : 0}px`,
	width: 0,
	height: 0,
	transform:
		props.kind === "steam"
			? `translateZ(${props.z + 6}px) rotateZ(${-props.rot}deg) rotateX(${-props.tilt}deg)`
			: undefined,
	transformStyle: "preserve-3d",
}));
</script>

<template>
	<div v-if="particles.length" class="pointer-events-none absolute" :style="frame">
		<div
			v-for="p in particles"
			:key="p.i"
			v-loop="p.loop"
			class="pointer-events-none absolute rounded-full"
			:class="kind === 'steam' ? tone : DOT"
			:style="{
				left: `${p.left}px`,
				top: `${p.top}px`,
				width: `${p.s}px`,
				height: `${p.s}px`,
				opacity: 0,
				transform: p.transform,
			}"
		/>
	</div>
</template>
