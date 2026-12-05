frappe.listview_settings["Journal Entry"] = {
	add_fields: ["voucher_type", "posting_date", "total_debit", "company", "remark", "reversal_of"],
	formatters: {
		voucher_type: function (value, df, doc) {
			if (doc.reversal_of && value == "Exchange Rate Revaluation") {
				return __("Reversal Of Exchange Rate Revaluation");
			}
			return __(value);
		},
	},
};
