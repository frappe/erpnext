frappe.views.calendar["Timesheet"] = {
	field_map: {
		start: "start_date",
		end: "end_date",
		name: "parent",
		id: "name",
		allDay: "allDay",
		child_name: "name",
		title: "title",
	},
	style_map: {
		0: "info",
		1: "standard",
		2: "danger",
	},
	gantt: true,
	gantt_statuses: {
		never_late: true,
	},
	gantt_note: {
		field: "total_hours",
		text: (hours) => __("{0} h", [flt(hours, 2)]),
		total: true,
	},
	filters: [
		{
			fieldtype: "Link",
			fieldname: "project",
			options: "Project",
			label: __("Project"),
		},
		{
			fieldtype: "Link",
			fieldname: "employee",
			options: "Employee",
			label: __("Employee"),
		},
	],
	get_events_method: "erpnext.projects.doctype.timesheet.timesheet.get_events",
};
