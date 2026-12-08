// Copyright (c) 2016, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Asset Category", {
	onload: function (frm) {
		frm.add_fetch("company_name", "accumulated_depreciation_account", "accumulated_depreciation_account");
		frm.add_fetch("company_name", "depreciation_expense_account", "depreciation_expense_account");

		frm.set_query("fixed_asset_account", "accounts", function (doc, cdt, cdn) {
			var d = locals[cdt][cdn];
			return {
				filters: {
					account_type: "Fixed Asset",
					root_type: "Asset",
					is_group: 0,
					company: d.company_name,
				},
			};
		});

		frm.set_query("accumulated_depreciation_account", "accounts", function (doc, cdt, cdn) {
			var d = locals[cdt][cdn];
			return {
				filters: {
					account_type: "Accumulated Depreciation",
					is_group: 0,
					company: d.company_name,
				},
			};
		});

		frm.set_query("depreciation_expense_account", "accounts", function (doc, cdt, cdn) {
			var d = locals[cdt][cdn];
			return {
				filters: {
					account_type: "Depreciation",
					root_type: ["in", ["Expense", "Income"]],
					is_group: 0,
					company: d.company_name,
				},
			};
		});

		frm.set_query("capital_work_in_progress_account", "accounts", function (doc, cdt, cdn) {
			var d = locals[cdt][cdn];
			return {
				filters: {
					account_type: "Capital Work in Progress",
					is_group: 0,
					company: d.company_name,
				},
			};
		});
	},
});
<<<<<<< HEAD
=======

frappe.ui.form.on("Asset Category Account", {
	company_name: async function (frm, cdt, cdn) {
		const company = locals[cdt][cdn].company_name;
		if (!company) return;

		// fetch from the server, because the boot data can be older than the Company
		const get_account = (purpose) =>
			frappe.xcall(
				"erpnext.accounts.default_accounts.get_company_default_account",
				{
					company,
					purpose,
				},
				"GET"
			);
		const [accumulated_depreciation_account, depreciation_expense_account] = await Promise.all([
			get_account("ACCUMULATED_DEPRECIATION"),
			get_account("DEPRECIATION_EXPENSE"),
		]);

		frappe.model.set_value(cdt, cdn, {
			accumulated_depreciation_account: accumulated_depreciation_account || "",
			depreciation_expense_account: depreciation_expense_account || "",
		});
	},
});
>>>>>>> 2c855d5 (refactor: use GET / QUERY for endpoints that only read data)
