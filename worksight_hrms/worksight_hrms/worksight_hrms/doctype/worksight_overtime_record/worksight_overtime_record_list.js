frappe.listview_settings["WorkSight Overtime Record"] = {
	add_fields: ["status"],
	has_indicator_for_draft: true,
	has_indicator_for_cancelled: true,
	get_indicator(doc) {
		const status =
			doc.status ||
			(doc.docstatus === 2 ? "Cancelled" : doc.docstatus === 1 ? "Approved" : "Pending");
		const color_map = {
			Pending: "orange",
			Approved: "green",
			Rejected: "red",
			"Synced to Payroll": "green",
			Cancelled: "red",
		};
		return [__(status), color_map[status] || "gray", `status,=,${status}`];
	},
};
