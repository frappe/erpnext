// Copyright (c) 2023, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.listview_settings["Pick List"] = {
	get_indicator: function (doc) {
		const status_colors = {
			Draft: "red",
			Open: "orange",
			"Partly Delivered": "orange",
			"Partially Transferred": "yellow",
			Completed: "green",
			Cancelled: "red",
		};
		return [__(doc.status, null, "Pick List"), status_colors[doc.status], "status,=," + doc.status];
	},
};
