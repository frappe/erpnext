// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.query_reports["Loyalty Ledger Variance"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{
			fieldname: "from_date",
			label: __("From Date"),
			fieldtype: "Date",
			default: frappe.datetime.add_months(frappe.datetime.get_today(), -1),
			reqd: 1,
		},
		{
			fieldname: "to_date",
			label: __("To Date"),
			fieldtype: "Date",
			default: frappe.datetime.get_today(),
			reqd: 1,
		},
		{
			fieldname: "customer",
			label: __("Customer"),
			fieldtype: "Link",
			options: "Customer",
		},
		{
			fieldname: "loyalty_program",
			label: __("Loyalty Program"),
			fieldtype: "Link",
			options: "Loyalty Program",
		},
	],

	get_datatable_options(options) {
		return Object.assign(options, { checkboxColumn: true });
	},

	onload(report) {
		if (!frappe.model.can_create("Loyalty Point Adjustment")) return;

		report.page.add_inner_button(__("Create Loyalty Point Adjustments"), () => {
			const vouchers = report.datatable.rowmanager
				.getCheckedRows()
				.map((index) => report.data[index])
				.map((row) => [row.voucher_type, row.voucher_no]);
			if (!vouchers.length) {
				frappe.throw(__("Please select the invoices to correct."));
			}

			frappe
				.call({
					method: "erpnext.accounts.report.loyalty_ledger_variance.loyalty_ledger_variance.create_loyalty_point_adjustments",
					args: { filters: report.get_filter_values(), vouchers },
					freeze: true,
				})
				.then(({ message }) => {
					if (!message) return;

					const links = message.map((name) =>
						frappe.utils.get_form_link("Loyalty Point Adjustment", name, true)
					);
					frappe.msgprint({
						title: __("Draft adjustments created"),
						message: __("Check and submit them to correct the points: {0}", [links.join(", ")]),
						indicator: "green",
					});
				});
		});
	},
};
