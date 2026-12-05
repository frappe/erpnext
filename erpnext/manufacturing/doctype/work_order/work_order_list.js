frappe.listview_settings["Work Order"] = {
	add_fields: [
		"bom_no",
		"status",
		"sales_order",
		"qty",
		"produced_qty",
		"expected_delivery_date",
		"planned_start_date",
		"planned_end_date",
	],
	filters: [["status", "!=", "Stopped"]],
	get_indicator: function (doc) {
		if (doc.status === "Submitted") {
			return [__("Not Started", null, "Work Order"), "orange", "status,=,Submitted"];
		} else {
			return [
				__(doc.status, null, "Work Order"),
				{
					Draft: "red",
					Stopped: "red",
					"Not Started": "red",
					"In Process": "orange",
					Completed: "green",
					"Stock Reserved": "blue",
					"Stock Partially Reserved": "orange",
					Cancelled: "gray",
				}[doc.status],
				"status,=," + doc.status,
			];
		}
	},
};
