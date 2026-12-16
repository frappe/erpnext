frappe.listview_settings["Asset Repair"] = {
	add_fields: ["repair_status"],
	get_indicator: function (doc) {
		if (doc.repair_status == "Pending") {
			return [__("Pending", null, "Asset Repair"), "orange"];
		} else if (doc.repair_status == "Completed") {
			return [__("Completed", null, "Asset Repair"), "green"];
		} else if (doc.repair_status == "Cancelled") {
			return [__("Cancelled", null, "Asset Repair"), "red"];
		}
	},
};
