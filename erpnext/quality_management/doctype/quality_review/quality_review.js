// Copyright (c) 2018, Frappe and contributors
// For license information, please see license.txt

frappe.ui.form.on("Quality Review", {
	goal: function (frm) {
		return frappe.db.get_doc("Quality Goal", frm.doc.goal).then((goal) => {
			frm.clear_table("reviews");
			for (const d of goal.objectives) {
				frm.add_child("reviews", { objective: d.objective, target: d.target, uom: d.uom });
			}
			frm.refresh();
		});
	},
});
