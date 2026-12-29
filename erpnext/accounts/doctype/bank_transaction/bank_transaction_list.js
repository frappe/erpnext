// Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.listview_settings["Bank Transaction"] = {
	add_fields: ["unallocated_amount"],
	get_indicator: function (doc) {
		if (doc.docstatus == 2) {
			return [__("Cancelled", null, "Bank Transaction"), "red", "docstatus,=,2"];
		} else if (flt(doc.unallocated_amount) <= 0) {
			return [__("Reconciled", null, "Bank Transaction"), "green", "unallocated_amount,=,0"];
		} else if (flt(doc.unallocated_amount) > 0) {
			return [__("Unreconciled", null, "Bank Transaction"), "orange", "unallocated_amount,>,0"];
		}
	},
};
