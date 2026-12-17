// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Periodic Quality Check", {
	refresh(frm) {
		frm.set_query("item_code", () => ({ filters: { has_batch_no: 1 } }));
		set_intro(frm);
	},
	apply_on: set_intro,
	item_code: set_intro,
	item_group: set_intro,
	inspection_template: set_intro,
	retest_interval_days: set_intro,
});

function set_intro(frm) {
	const days = frm.doc.retest_interval_days;
	const subject =
		frm.doc.apply_on === "Item Group"
			? frm.doc.item_group && `batches of ${frm.doc.item_group} items`
			: frm.doc.item_code && `batches of ${frm.doc.item_code}`;
	if (!days || !subject) {
		frm.set_intro("");
		return;
	}

	const template = frm.doc.inspection_template ? ` with "${frm.doc.inspection_template}"` : "";
	frm.set_intro(
		`Every ${days} days, ${subject} move to their store's QC warehouse for a re-test${template}.`
	);
}
