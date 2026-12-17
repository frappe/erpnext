// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.views.calendar["Sales Order"] = {
	field_map: {
		start: "delivery_date",
		end: "delivery_date",
		id: "name",
		title: "customer_name",
		allDay: "allDay",
		convertToUserTz: "convertToUserTz",
	},
	gantt: true,
	// validate_delivery_date sets it from the items on each save
	gantt_locked: __(
		"The delivery date comes from the items. To change it, open the order and update its items."
	),
	gantt_statuses: {
		// the Gantt shows the delivery date
		done: ["To Bill", "Completed"],
		stopped: ["Closed"],
		never_late: ["Draft", "On Hold", "To Pay"],
	},
	filters: [
		{
			fieldtype: "Link",
			fieldname: "customer",
			options: "Customer",
			label: __("Customer"),
		},
		{
			fieldtype: "Select",
			fieldname: "delivery_status",
			options: "Not Delivered\nFully Delivered\nPartly Delivered\nClosed\nNot Applicable",
			label: __("Delivery Status"),
		},
		{
			fieldtype: "Select",
			fieldname: "billing_status",
			options: "Not Billed\nFully Billed\nPartly Billed\nClosed",
			label: __("Billing Status"),
		},
	],
	get_events_method: "erpnext.selling.doctype.sales_order.sales_order.get_events",
	get_css_class: function (data) {
		if (data.status == "Closed") {
			return "success";
		}
		if (data.delivery_status == "Not Delivered") {
			return "danger";
		} else if (data.delivery_status == "Partly Delivered") {
			return "warning";
		} else if (data.delivery_status == "Fully Delivered") {
			return "success";
		}
	},
};
