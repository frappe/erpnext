// Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Driver", {
	setup: function (frm) {
		frm.set_query("transporter", function () {
			return {
				filters: {
					is_transporter: 1,
				},
			};
		});
	},

	refresh: function (frm) {
		frm.set_query("address", function () {
			return {
				query: "erpnext.accounts.custom.address.address_query",
				filters: {
					is_your_company_address: !frm.doc.transporter ? 1 : 0,
				},
			};
		});
	},

	transporter: function (frm, cdt, cdn) {
		if (!frm.doc.transporter) return;

		const transporter = frm.doc.transporter;
		frappe.call({
			type: "GET",
			method: "frappe.contacts.doctype.address.address.get_default_address",
			args: {
				doctype: "Supplier",
				name: transporter,
			},
			callback: function (r) {
				if (frm.doc.transporter === transporter) {
					frappe.model.set_value(cdt, cdn, "address", r.message);
				}
			},
		});
	},
});
