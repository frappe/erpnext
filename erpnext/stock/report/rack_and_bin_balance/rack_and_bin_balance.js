// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.query_reports["Rack and Bin Balance"] = {
	formatter: erpnext.utils.format_serial_batch_number,
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_default("company"),
			reqd: 1,
		},
		{
			fieldname: "warehouse",
			label: __("Warehouse"),
			fieldtype: "Link",
			options: "Warehouse",
			get_query: () => ({
				filters: { is_group: 0, company: frappe.query_report.get_filter_value("company") },
			}),
		},
		{
			fieldname: "rack",
			label: __("Rack"),
			fieldtype: "Link",
			options: "Rack",
			get_query: () => ({ filters: get_place_filters() }),
		},
		{
			fieldname: "bin",
			label: __("Bin"),
			fieldtype: "Link",
			options: "Bin",
			get_query: () => {
				const rack = frappe.query_report.get_filter_value("rack");
				return { filters: { ...get_place_filters(), ...(rack && { rack }) } };
			},
		},
		{
			fieldname: "item_code",
			label: __("Item Code"),
			fieldtype: "Link",
			options: "Item",
		},
	],
};

function get_place_filters() {
	const warehouse = frappe.query_report.get_filter_value("warehouse");
	return warehouse ? { warehouse } : { company: frappe.query_report.get_filter_value("company") };
}
