frappe.listview_settings["Sales Forecast"] = {
	add_fields: ["status"],
	get_indicator: function (doc) {
		if (doc.status === "Planned") {
			// Closed
			return [__("Planned", null, "Sales Forecast"), "orange", "status,=,Planned"];
		} else if (doc.status === "MPS Generated") {
			// on hold
			return [__("MPS Generated", null, "Sales Forecast"), "green", "status,=,MPS Generated"];
		}
	},
};
