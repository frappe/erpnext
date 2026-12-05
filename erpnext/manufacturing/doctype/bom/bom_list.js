frappe.listview_settings["BOM"] = {
	add_fields: ["is_active", "is_default", "total_cost", "has_variants"],
	get_indicator: function (doc) {
		if (doc.is_active && doc.has_variants) {
			return [__("Template", null, "BOM"), "orange", "has_variants,=,1"];
		} else if (doc.is_default) {
			return [__("Default", null, "BOM"), "green", "is_default,=,1"];
		} else if (doc.is_active) {
			return [__("Active", null, "BOM"), "blue", "is_active,=,1"];
		} else if (!doc.is_active) {
			return [__("Not active", null, "BOM"), "gray", "is_active,=,0"];
		}
	},
};

frappe.help.youtube_id["BOM"] = "hDV0c1OeWLo";
