frappe.listview_settings["Supplier"] = {
	add_fields: ["supplier_name", "supplier_group", "image", "on_hold", "disabled", "is_frozen"],
	get_indicator: function (doc) {
		if (cint(doc.disabled)) {
			return [__("Disabled", null, "Supplier"), "gray", "disabled,=,1"];
		} else if (cint(doc.on_hold)) {
			return [__("On Hold", null, "Supplier"), "red", "on_hold,=,1"];
		} else if (cint(doc.is_frozen)) {
			return [__("Frozen", null, "Supplier"), "orange", "is_frozen,=,1"];
		} else {
			return [__("Active", null, "Supplier"), "green", "disabled,=,0|on_hold,=,0|is_frozen,=,0"];
		}
	},
};
