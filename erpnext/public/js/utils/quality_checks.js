frappe.provide("erpnext.utils");

erpnext.utils.add_quality_check_buttons = function (frm) {
	if (frm.is_new()) return;

	const link_field = frm.doctype === "Item" ? "item_code" : "item_group";
	const add_button = (fieldname, doctype, label) => {
		const grid = frm.fields_dict[fieldname]?.grid;
		if (!grid) return;
		grid.add_custom_button(label, () =>
			frappe.new_doc(doctype, { apply_on: frm.doctype, [link_field]: frm.doc.name })
		);
	};

	add_button("applicable_quality_triggers", "Quality Trigger", __("New Quality Trigger"));
	add_button("applicable_periodic_checks", "Periodic Quality Check", __("New Periodic Check"));
};
