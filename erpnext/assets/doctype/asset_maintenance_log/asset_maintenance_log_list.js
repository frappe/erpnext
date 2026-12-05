frappe.listview_settings["Asset Maintenance Log"] = {
	add_fields: ["maintenance_status"],
	has_indicator_for_draft: 1,
	get_indicator: function (doc) {
		if (doc.maintenance_status == "Planned") {
			return [
				__(doc.maintenance_status, null, "Asset Maintenance Log"),
				"orange",
				"maintenance_status,=," + doc.maintenance_status,
			];
		} else if (doc.maintenance_status == "Completed") {
			return [
				__(doc.maintenance_status, null, "Asset Maintenance Log"),
				"green",
				"maintenance_status,=," + doc.maintenance_status,
			];
		} else if (doc.maintenance_status == "Cancelled") {
			return [
				__(doc.maintenance_status, null, "Asset Maintenance Log"),
				"red",
				"maintenance_status,=," + doc.maintenance_status,
			];
		} else if (doc.maintenance_status == "Overdue") {
			return [
				__(doc.maintenance_status, null, "Asset Maintenance Log"),
				"red",
				"maintenance_status,=," + doc.maintenance_status,
			];
		}
	},
};
