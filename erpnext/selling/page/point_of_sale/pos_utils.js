frappe.provide("erpnext.PointOfSale");

// The amount to collect: the Grand Total when the invoice has Disable Rounded Total set
// (copied from the POS Profile), else the Rounded Total. Same check as taxes_and_totals.js.
// A zero Rounded Total (rounding disabled) falls back to the Grand Total, as the server does.
erpnext.PointOfSale.get_payable_total = function (doc) {
	const disable_rounded_total = frappe.meta.get_docfield(doc.doctype, "disable_rounded_total", doc.name)
		? doc.disable_rounded_total
		: frappe.sys_defaults.disable_rounded_total;
	if (cint(disable_rounded_total)) return flt(doc.grand_total);
	return flt(doc.rounded_total) || flt(doc.grand_total);
};
