// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Loyalty Point Adjustment", {
	setup(frm) {
		frm.set_query("loyalty_program", () => ({ filters: { company: frm.doc.company } }));
	},

	onload(frm) {
		if (frm.is_new() && frm.doc.customer && !frm.doc.loyalty_program) {
			frm.trigger("customer");
		}
	},

	async customer(frm) {
		if (!frm.doc.customer) return;

		const { message } = await frappe.db.get_value("Customer", frm.doc.customer, "loyalty_program");
		if (message?.loyalty_program) {
			frm.set_value("loyalty_program", message.loyalty_program);
		}
	},
});
