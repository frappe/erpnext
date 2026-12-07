frappe.provide("erpnext.PointOfSale");

// The amount to collect: the Grand Total when the invoice has Disable Rounded Total set
// (copied from the POS Profile), else the Rounded Total. Same check as taxes_and_totals.js.
erpnext.PointOfSale.get_payable_total = function (doc) {
	const disable_rounded_total = frappe.meta.get_docfield(doc.doctype, "disable_rounded_total", doc.name)
		? doc.disable_rounded_total
		: frappe.sys_defaults.disable_rounded_total;
	return cint(disable_rounded_total) ? doc.grand_total : doc.rounded_total;
};
