frappe.listview_settings["Journal Entry"] = {
	add_fields: ["voucher_type", "posting_date", "total_debit", "company", "remark", "reversal_of"],
	formatters: {
		voucher_type: function (value, df, doc) {
			const label =
				doc.reversal_of && value == "Exchange Rate Revaluation"
					? __("Reversal Of Exchange Rate Revaluation")
					: __(value, null, "Journal Entry");
			const filter = frappe.utils.escape_html(`voucher_type,=,${value}`);

			return `<a class="filterable ellipsis" data-filter="${filter}">${label}</a>`;
		},
	},
};
