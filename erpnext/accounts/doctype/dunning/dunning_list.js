frappe.listview_settings["Dunning"] = {
	get_indicator: function (doc) {
		if (doc.status === "Resolved") {
			return [__("Resolved", null, "Dunning"), "green", "status,=,Resolved"];
		} else {
			return [__("Unresolved", null, "Dunning"), "red", "status,=,Unresolved"];
		}
	},
};
