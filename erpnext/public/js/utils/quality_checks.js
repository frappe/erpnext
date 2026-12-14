frappe.provide("erpnext.utils");

// The quality tables are virtual and read-only, so desk hides them while they are empty:
// the create actions live in the form's Create menu, which is always there.
erpnext.utils.add_quality_check_buttons = function (frm) {
	if (frm.is_new()) return;

	const link_field = frm.doctype === "Item" ? "item_code" : "item_group";
	const create = (doctype, label) =>
		frm.add_custom_button(
			label,
			() => frappe.new_doc(doctype, { apply_on: frm.doctype, [link_field]: frm.doc.name }),
			__("Create")
		);

	create("Quality Trigger", __("Quality Trigger"));
	if (frm.doctype === "Item Group" || frm.doc.has_batch_no) {
		create("Periodic Quality Check", __("Periodic Quality Check"));
	}
};
