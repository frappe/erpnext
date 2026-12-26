// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.views.calendar["Task"] = {
	field_map: {
		start: "exp_start_date",
		end: "exp_end_date",
		id: "name",
		title: "subject",
		allDay: "allDay",
		progress: "progress",
	},
	gantt: true,
	gantt_statuses: {
		done: ["Completed"],
		stopped: ["Cancelled"],
		// ERPNext keeps one in review from being overdue until its review date
		never_late: ["Template", "Pending Review"],
	},
	// as reschedule_dependent_tasks
	gantt_moves_waiting: (task, waits_for) =>
		["Open", "Working", "Overdue"].includes(task.status) &&
		(task.project || null) === (waits_for.project || null),
	filters: [
		{
			fieldtype: "Link",
			fieldname: "project",
			options: "Project",
			label: __("Project"),
		},
	],
	get_events_method: "frappe.desk.calendar.get_events",
};
