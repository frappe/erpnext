// Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Subscription Plan", {
	subscription_plan: function (frm) {
		erpnext.utils.check_payments_app();
	},
});
