import { is_done, matches_search } from "./tasks.js";

const __ = (...args) => window.__(...args);

// finished groups start folded
export const FOLDED_STATUSES = ["Completed", "Cancelled"];

/**
 * One group per status, in the order of the Status field's options, then the tasks whose status is
 * empty or no longer an option, as Customize Form can change them.
 */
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

/** A top-level parent task: grouped by parent task, it is a card's header, not a row. */
export const is_card_parent = (task) => Boolean(task.is_group && !task.parent_task);

/** Tasks under a top-level parent, however deep, that count towards its progress. */
const tasks_under = (phase, tasks) =>
	tasks.filter((task) => !task.is_group && task.top_parent === phase.name && task.status !== "Cancelled");

const by_plan = (a, b) =>
	(a.exp_start_date || "9999").localeCompare(b.exp_start_date || "9999") ||
	(a.exp_end_date || "9999").localeCompare(b.exp_end_date || "9999") ||
	String(a.creation).localeCompare(String(b.creation));

/**
 * One group per top-level parent task, in plan order, then the tasks with no parent the user can
 * read. While searching, a card shows its matching tasks, or all of them when its parent task
 * matches; a card with neither is left out.
 */
export function parent_groups(tasks, rows, text = "") {
	const found = (task) => matches_search(task, text);
	const groups = tasks
		.filter(is_card_parent)
		.sort(by_plan)
		.map((phase) => {
			const under = tasks_under(phase, tasks);
			const in_card = rows.filter((task) => task.top_parent === phase.name);
			return {
				key: phase.name,
				label: phase.subject || phase.name,
				phase,
				items: found(phase) ? in_card : in_card.filter(found),
				done: under.filter((task) => task.status === "Completed").length,
				total: under.length,
				people: [
					...new Set(
						under.filter((task) => !is_done(task)).flatMap((task) => task.assigned_to || [])
					),
				],
			};
		})
		.filter((group) => !text || group.items.length || found(group.phase));
	const loose = rows.filter((task) => !task.top_parent && found(task));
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
