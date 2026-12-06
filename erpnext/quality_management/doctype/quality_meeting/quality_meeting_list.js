frappe.listview_settings["Quality Meeting"] = {
	add_fields: ["status"],
	get_indicator: function (doc) {
		if (doc.status == "Open") {
			return [__("Open", null, "Quality Meeting"), "red", "status=,Open"];
		} else if (doc.status == "Close") {
			return [__("Close", null, "Quality Meeting"), "green", ",status=,Close"];
		}
	},
};
