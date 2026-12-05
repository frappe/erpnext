frappe.listview_settings["Subscription"] = {
	get_indicator: function (doc) {
<<<<<<< HEAD
		if (doc.status === "Trialling") {
			return [__("Trialling"), "green"];
=======
		if (doc.status === "Trialing") {
			return [__("Trialing", null, "Subscription"), "green"];
>>>>>>> 5cb0e84 (fix: pass DocType as translation context in list view indicators)
		} else if (doc.status === "Active") {
			return [__("Active", null, "Subscription"), "green"];
		} else if (doc.status === "Completed") {
			return [__("Completed", null, "Subscription"), "green"];
		} else if (doc.status === "Past Due Date") {
			return [__("Past Due Date", null, "Subscription"), "orange"];
		} else if (doc.status === "Unpaid") {
			return [__("Unpaid", null, "Subscription"), "red"];
		} else if (doc.status === "Cancelled") {
			return [__("Cancelled", null, "Subscription"), "gray"];
		}
	},
};
