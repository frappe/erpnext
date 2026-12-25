const __ = (...args) => window.__(...args);

// Columns in order. `from` is the list width a column needs; all fit 870px, a form section's
// width without Full Width. Columns the user can't read are left out.
const COLUMNS = [
	{ field: "subject", label: () => __("Task"), width: "minmax(0,1fr)", from: 0 },
	{ field: "status", label: () => __("Status"), width: "8rem", from: 640 },
	{ field: "priority", label: () => __("Priority"), width: "6rem", from: 760 },
	{ field: "exp_start_date", label: () => __("Start date"), width: "6.5rem", from: 840 },
	{ field: "exp_end_date", label: () => __("End date"), width: "6.5rem", from: 0 },
	{ field: "progress", label: () => __("Progress"), width: "6rem", align: "end", from: 840 },
	{ field: "assigned_to", label: () => __("Assigned"), width: "6rem", unsorted: true, from: 640 },
];

export function visible_columns(fields, width) {
	const readable = new Set(fields);
	return COLUMNS.filter((column) => readable.has(column.field) && width >= column.from);
}

export const grid = (columns) => columns.map((column) => column.width);
