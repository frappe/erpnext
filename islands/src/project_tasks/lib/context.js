import { inject, provide, ref, watch } from "vue";

const TASKS = Symbol("project-tasks");

export const provideTasks = (context) => provide(TASKS, context);
export const useTasks = () => inject(TASKS);

/**
 * Edits shown before the server confirms them, until fresh tasks arrive. Refused edits are undone.
 * What `write` resolves to replaces the edit's values it has, as saved.
 */
export function useTaskEdits(source, send) {
	const changes = ref({});
	const saving = new Map();
	// each row's latest edit of each field: undoing an older, refused one would drop a newer value
	const latest = new Map();
	let edits = 0;

	watch(source, () => {
		changes.value = Object.fromEntries(
			Object.entries(changes.value).filter(([name]) => saving.get(name))
		);
	});

	const view = (task) => (changes.value[task.name] ? { ...task, ...changes.value[task.name] } : task);

	async function edit(task, values, write) {
		const id = ++edits;
		if (!latest.has(task.name)) latest.set(task.name, {});
		const latestOf = latest.get(task.name);
		for (const field in values) latestOf[field] = id;
		// this edit's fields that no newer edit has changed since
		const isLatest = (field) => field in values && latestOf[field] === id;
		changes.value = { ...changes.value, [task.name]: { ...changes.value[task.name], ...values } };
		saving.set(task.name, (saving.get(task.name) || 0) + 1);
		try {
			const result = (await write()) || {};
			const saved = Object.fromEntries(
				Object.entries(values).map(([field, value]) => [
					field,
					field in result ? result[field] : value,
				])
			);
			const current = Object.fromEntries(Object.entries(saved).filter(([field]) => isLatest(field)));
			changes.value = { ...changes.value, [task.name]: { ...changes.value[task.name], ...current } };
			// a status save can change progress, assignments and other tasks, so the list reloads;
			// other edits change only this row
			send(
				"tasks-changed",
				"status" in values ? { name: task.name } : { name: task.name, values: saved }
			);
		} catch {
			// the row's last edit saving: every edit that saved has sent its values, so the row shows
			// as saved, with values that arrived while this one was saving
			const { [task.name]: shown = {}, ...rest } = changes.value;
			if (saving.get(task.name) === 1) {
				changes.value = rest;
				return;
			}
			// this edit's fields go back to the row as saved; newer edits and other fields stay
			const kept = Object.fromEntries(Object.entries(shown).filter(([field]) => !isLatest(field)));
			changes.value = Object.keys(kept).length ? { ...rest, [task.name]: kept } : rest;
		} finally {
			saving.set(task.name, saving.get(task.name) - 1);
		}
	}

	return { view, edit };
}
