frappe.views.calendar["Job Card"] = {
	field_map: {
		start: "from_time",
		end: "to_time",
		id: "name",
		title: "subject",
		color: "color",
		allDay: "allDay",
		progress: "progress",
	},
	gantt: {
		field_map: {
			start: "expected_start_date",
			end: "expected_end_date",
			id: "name",
			title: "subject",
			color: "color",
			allDay: "allDay",
			progress: "progress",
		},
		// two job cards can't run on one workstation at once
		resource: "workstation",
	},
	gantt_statuses: {
		done: ["Completed"],
		not_started: ["Open", "Material Transferred", "Partially Transferred"],
		// "To Manufacture" only waits for its Stock Entry
		never_late: ["Submitted", "To Manufacture"],
		// as is_work_order_closed, which refuses every save
		stopped_with: { work_order: ["Closed", "Stopped"] },
	},
	gantt_minutes: "time_required",
	gantt_waits_for: {
		same: "work_order",
		fields: ["work_order", "sequence_id", "is_corrective_job_card"],
		of: (rows) => {
			// as validate_sequence_id, which skips rework job cards
			const open = rows.filter(
				(row) => row.docstatus === 0 && !row.is_corrective_job_card && row.sequence_id
			);
			const by_order = {};
			open.forEach((row) => (by_order[row.work_order] ||= []).push(row));
			return Object.fromEntries(
				open.map((row) => {
					const earlier = by_order[row.work_order].filter(
						(other) => other.sequence_id < row.sequence_id
					);
					const last = Math.max(...earlier.map((other) => other.sequence_id));
					const before = earlier.filter((other) => other.sequence_id === last);
					return [row.name, before.map((other) => other.name)];
				})
			);
		},
	},
	filters: [
		{
			fieldtype: "Link",
			fieldname: "employee",
			options: "Employee",
			label: __("Employee"),
		},
	],
	get_events_method: "erpnext.manufacturing.doctype.job_card.job_card.get_job_details",
};
