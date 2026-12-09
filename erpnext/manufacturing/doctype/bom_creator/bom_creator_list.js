frappe.listview_settings["BOM Creator"] = {
	add_fields: ["status"],
	get_indicator: function (doc) {
		if (doc.status === "Draft") {
			return [__("Draft", null, "BOM Creator"), "red", "status,=,Draft"];
		} else if (doc.status === "In Progress") {
			return [__("In Progress", null, "BOM Creator"), "orange", "status,=,In Progress"];
		} else if (doc.status === "Completed") {
			return [__("Completed", null, "BOM Creator"), "green", "status,=,Completed"];
		} else if (doc.status === "Cancelled") {
			return [__("Cancelled", null, "BOM Creator"), "red", "status,=,Cancelled"];
		} else if (doc.status === "Failed") {
			return [__("Failed", null, "BOM Creator"), "red", "status,=,Failed"];
		} else if (doc.status === "Submitted") {
			return [__("Submitted", null, "BOM Creator"), "blue", "status,=,Submitted"];
		}
	},
};
