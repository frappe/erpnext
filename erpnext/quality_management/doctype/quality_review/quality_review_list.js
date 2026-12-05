frappe.listview_settings["Quality Review"] = {
	add_fields: ["action"],
	get_indicator: function (doc) {
		if (doc.action == "No Action") {
			return [__("No Action", null, "Quality Review"), "green", "action,=,No Action"];
		} else if (doc.action == "Action Initialised") {
			return [__("Action Initialised", null, "Quality Review"), "red", "action,=,Action Initialised"];
		}
	},
};
