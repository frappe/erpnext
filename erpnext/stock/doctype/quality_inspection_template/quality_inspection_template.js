// Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Quality Inspection Template", {
	setup() {
		for (const fieldname of ["min_value", "max_value"]) {
			frappe.meta.get_docfield("Item Quality Inspection Parameter", fieldname).formatter = (
				value,
				df,
				options,
				doc
			) =>
				doc?.numeric && !doc.formula_based_criteria
					? frappe.form.formatters.Float(value, df, options, doc)
					: "";
		}
	},
});
