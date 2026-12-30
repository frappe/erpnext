// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.query_reports["Inventory Location Balance"] = {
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
			fieldname: "inventory_location",
			label: __("Inventory Location"),
			fieldtype: "Link",
			options: "Inventory Location",
			get_query: () => {
				const warehouse = frappe.query_report.get_filter_value("warehouse");
				return {
					filters: warehouse
						? { warehouse }
						: { company: frappe.query_report.get_filter_value("company") },
				};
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
