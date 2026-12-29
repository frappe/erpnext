const INDICATORS = {
	Pending: "orange",
	"Partially Paid": "yellow",
	Completed: "green",
};

frappe.listview_settings["Payment Order"] = {
	add_fields: ["status"],
	get_indicator: function (doc) {
		if (!INDICATORS[doc.status]) return;

		return [__(doc.status, null, "Payment Order"), INDICATORS[doc.status], `status,=,${doc.status}`];
	},
};
