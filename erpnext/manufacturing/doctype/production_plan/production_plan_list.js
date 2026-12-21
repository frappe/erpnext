frappe.listview_settings["Production Plan"] = {
	hide_name_column: true,
	add_fields: ["status"],
	filters: [["status", "!=", "Closed"]],
	get_indicator: function (doc) {
		if (doc.status === "Submitted") {
			return [__("Not Started", null, "Production Plan"), "orange", "status,=,Submitted"];
		} else {
			return [
				__(doc.status, null, "Production Plan"),
				{
					Draft: "red",
					"In Process": "orange",
					Completed: "green",
					"Material Requested": "yellow",
					Cancelled: "gray",
					Closed: "grey",
				}[doc.status],
				"status,=," + doc.status,
			];
		}
	},
};
