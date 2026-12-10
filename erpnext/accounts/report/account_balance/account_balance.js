// Copyright (c) 2016, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.query_reports["Account Balance"] = {
	filters: [
		{
			fieldname: "report_date",
			default: frappe.datetime.get_today(),
		},
	],
};
