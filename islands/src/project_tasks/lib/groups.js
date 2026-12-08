import { matches_search } from "./tasks.js";

const __ = (...args) => window.__(...args);

// finished groups start folded
export const FOLDED_STATUSES = ["Completed", "Cancelled"];

/** One group per status, in the Status field's order, then "No status" for anything else. */
export function status_groups(work, statuses = []) {
	const groups = statuses
		.map((status) => ({
			key: status,
			label: __(status),
			items: work.filter((task) => task.status === status),
		}))
		.filter((group) => group.items.length);
	const other = work.filter((task) => !statuses.includes(task.status));
	if (other.length) groups.push({ key: "", label: __("No status"), items: other });
	return groups;
}

/** A top-level parent task, shown as a group label when grouped by parent task. */
export const is_group_parent = (task) => Boolean(task.is_group && !task.parent_task);

/** Each top-level parent's done/total and people on open tasks, in one pass. Skips cancelled tasks. */
function phase_stats(tasks) {
	const stats = new Map();
	for (const task of tasks) {
		if (task.is_group || !task.top_parent || task.status === "Cancelled") continue;
		let phase = stats.get(task.top_parent);
		if (!phase) stats.set(task.top_parent, (phase = { done: 0, total: 0, people: new Set() }));
		phase.total++;
		if (task.status === "Completed") phase.done++;
		else for (const user of task.assigned_to || []) phase.people.add(user);
	}
	return stats;
}
const NO_TASKS = { done: 0, total: 0, people: new Set() };

const by_plan = (a, b) =>
	(a.exp_start_date || "9999").localeCompare(b.exp_start_date || "9999") ||
	(a.exp_end_date || "9999").localeCompare(b.exp_end_date || "9999") ||
	String(a.creation).localeCompare(String(b.creation));

/**
 * One group per top-level parent task, in plan order, then "No parent task". While searching, a
 * group shows its matching tasks, or all of them when the parent task itself matches.
 */
export function parent_groups(tasks, rows, text = "") {
	const found = (task) => matches_search(task, text);
	const stats = phase_stats(tasks);
	// rows by group, in order
	const in_groups = new Map();
	const loose = [];
	for (const task of rows) {
		if (!task.top_parent) {
			if (found(task)) loose.push(task);
		} else if (in_groups.has(task.top_parent)) {
			in_groups.get(task.top_parent).push(task);
		} else {
			in_groups.set(task.top_parent, [task]);
		}
	}
	const groups = tasks
		.filter(is_group_parent)
		.sort(by_plan)
		.map((phase) => {
			const in_group = in_groups.get(phase.name) || [];
			const { done, total, people } = stats.get(phase.name) || NO_TASKS;
			return {
				key: phase.name,
				label: phase.subject || phase.name,
				phase,
				items: found(phase) ? in_group : in_group.filter(found),
				done,
				total,
				people: [...people],
			};
		})
		.filter((group) => !text || group.items.length || found(group.phase));
	if (loose.length) {
		groups.push({
			key: "",
			label: __("No parent task"),
			phase: null,
			items: loose,
		});
	}
	return groups;
}

/** Parent tasks whose tasks are all finished start folded. */
export const finished_phases = (groups) =>
	groups
		.filter((group) => group.phase && group.total && group.done === group.total)
		.map((group) => group.key);
