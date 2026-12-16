frappe.listview_settings["Putaway Rule"] = {
	add_fields: ["disable"],
	get_indicator: (doc) => {
		if (doc.disable) {
			return [__("Disabled", null, "Putaway Rule"), "darkgrey", "disable,=,1"];
		} else {
			return [__("Active", null, "Putaway Rule"), "blue", "disable,=,0"];
		}
	},

	reports: [
		{
			name: "Warehouse Capacity Summary",
			route: "/app/warehouse-capacity-summary",
		},
	],
};
