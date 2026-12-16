frappe.listview_settings["Project"] = {
	add_fields: ["status", "priority", "is_active", "percent_complete", "expected_end_date", "project_name"],
	filters: [["status", "=", "Open"]],
	get_indicator: function (doc) {
		if (doc.status == "Open" && doc.percent_complete) {
			return [__("{0}%", [cint(doc.percent_complete)]), "orange", "percent_complete,>,0|status,=,Open"];
		} else if (doc.status == "On hold") {
			return [__("On hold", null, "Project"), "blue", "status,=,On hold"];
		} else {
			return [
				__(doc.status, null, "Project"),
				frappe.utils.guess_colour(doc.status),
				"status,=," + doc.status,
			];
		}
	},
};
