// Overdue keeps the Task list's red; Cancelled stays grey
const STATUS_THEMES = {
	Open: "blue",
	Working: "amber",
	"Pending Review": "violet",
	Overdue: "red",
	Completed: "green",
	Cancelled: "gray",
	Template: "gray",
};

export const status_theme = (status) => STATUS_THEMES[status] || "gray";

// icons in Frappe's sprite, as the board shows them
export const PRIORITY_ICONS = {
	Urgent: "priority-urgent",
	High: "priority-high",
	Medium: "priority-medium",
	Low: "priority-low",
};

/** Whether the subject or ID contains `text` (trimmed, lower case). */
export const matches_search = (task, text) =>
	!text || (task.subject || "").toLowerCase().includes(text) || task.name.toLowerCase().includes(text);

export const is_done = (task) => task.status === "Completed" || task.status === "Cancelled";

// a task in one of these takes no subtasks, as the task dialog and create_task refuse them
const FINISHED_STATUSES = ["Completed", "Cancelled", "Template"];
export const takes_subtasks = (task) => !FINISHED_STATUSES.includes(task.status);

// sortable columns; `first` is the direction on the first click
const SORTS = {
	subject: { first: "asc", get: (task) => (task.subject || "").toLowerCase() || null },
	status: { first: "asc", select: true },
	priority: { first: "desc", select: true },
	exp_start_date: { first: "asc", get: (task) => task.exp_start_date || null },
	exp_end_date: { first: "asc", get: (task) => task.exp_end_date || null },
	progress: { first: "desc", get: (task) => task.progress ?? null },
};

// the order while no column is sorted
const DEFAULT_SORT = { field: "exp_end_date", dir: "asc" };

/** Compare function for `sort`: Select fields by option order, empties last, ties by creation. */
export function sorter(sort, options = {}) {
	const { field, dir } = sort || DEFAULT_SORT;
	const spec = SORTS[field];
	const order = spec.select ? options[field] || [] : null;
	const get = spec.select
		? (task) => {
				const position = order.indexOf(task[field]);
				return task[field] && position >= 0 ? position : null;
		  }
		: spec.get;
	const sign = dir === "asc" ? 1 : -1;

	return (a, b) => {
		const x = get(a);
		const y = get(b);
		if (x === null || y === null) {
			if (x !== y) return x === null ? 1 : -1;
		} else {
			const diff = typeof x === "number" ? x - y : String(x).localeCompare(String(y));
			if (diff) return sign * diff;
		}
		return String(a.creation).localeCompare(String(b.creation));
	};
}

/** The sort after a click on a column: its first direction, the other one, then none (null). */
export function next_sort(sort, field) {
	const { first } = SORTS[field];
	if (sort?.field !== field) return { field, dir: first };
	return sort.dir === first ? { field, dir: first === "asc" ? "desc" : "asc" } : null;
}
