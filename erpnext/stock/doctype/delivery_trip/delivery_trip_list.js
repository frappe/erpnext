frappe.listview_settings["Delivery Trip"] = {
	add_fields: ["status"],
	get_indicator: function (doc) {
		if (["Cancelled", "Draft"].includes(doc.status)) {
			return [__(doc.status, null, "Delivery Trip"), "red", "status,=," + doc.status];
		} else if (["In Transit", "Scheduled"].includes(doc.status)) {
			return [__(doc.status, null, "Delivery Trip"), "orange", "status,=," + doc.status];
		} else if (doc.status === "Completed") {
			return [__(doc.status, null, "Delivery Trip"), "green", "status,=," + doc.status];
		}
	},
};
