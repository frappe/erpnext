frappe.listview_settings["Subscription"] = {
	get_indicator: function (doc) {
		if (doc.status === "Trialling") {
			return [__("Trialling", null, "Subscription"), "green"];
		} else if (doc.status === "Active") {
			return [__("Active", null, "Subscription"), "green"];
		} else if (doc.status === "Completed") {
			return [__("Completed", null, "Subscription"), "green"];
		} else if (doc.status === "Past Due Date") {
			return [__("Past Due Date"), "orange"];
		} else if (doc.status === "Unpaid") {
			return [__("Unpaid", null, "Subscription"), "red"];
		} else if (doc.status === "Cancelled") {
			return [__("Cancelled", null, "Subscription"), "gray"];
		}
	},
};
