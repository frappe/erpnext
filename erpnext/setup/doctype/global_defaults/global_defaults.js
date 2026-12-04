// Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.ui.form.on("Global Defaults", {
	onload: function (frm) {
		frm.trigger("get_distance_uoms");
	},
	validate: function (frm) {
		frm.call("get_defaults", null, (r) => {
			frappe.sys_defaults = r.message;
		});
	},
	get_distance_uoms: function (frm) {
		let units = [];

		frappe.db
			.get_list("UOM Conversion Factor", {
				filters: { category: "Length" },
				pluck: "to_uom",
				limit: 500,
			})
			.then((uoms) => units.push(...uoms));
		frm.set_query("default_distance_unit", function () {
			return { filters: { name: ["IN", units] } };
		});
	},
});
