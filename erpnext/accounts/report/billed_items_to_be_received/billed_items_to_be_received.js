// Copyright (c) 2016, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.query_reports["Billed Items To Be Received"] = {
	filters: [
		{
			fieldname: "posting_date",
			default: frappe.datetime.get_today(),
		},
	],
};
