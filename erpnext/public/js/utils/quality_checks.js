frappe.provide("erpnext.utils");

const QUALITY_TABLES = {
	applicable_quality_triggers: { doctype: "Quality Trigger", link_field: "quality_trigger" },
	applicable_periodic_checks: {
		doctype: "Periodic Quality Check",
		link_field: "periodic_quality_check",
	},
};

// The quality tables are virtual and read-only, so desk hides them while they are empty:
// the create actions live in the form's Create menu, which is always there.
erpnext.utils.add_quality_check_buttons = function (frm) {
	if (frm.is_new()) return;

	const create = (doctype) =>
		frm.add_custom_button(
			__(doctype),
			() => erpnext.utils.edit_quality_record(frm, doctype),
			__("Create")
		);

	create("Quality Trigger");
	if (frm.doctype === "Item Group" || frm.doc.has_batch_no) {
		create("Periodic Quality Check");
	}
};

// A row click edits its record in a dialog on the same form, instead of opening the read-only row.
erpnext.utils.quality_table_events = function () {
	const events = {};
	for (const [fieldname, { doctype, link_field }] of Object.entries(QUALITY_TABLES)) {
		events[`${fieldname}_on_form_rendered`] = (frm) => {
			const grid_row = frm.cur_grid;
			if (!grid_row?.doc) return;
			const name = grid_row.doc[link_field];
			grid_row.toggle_view(false);
			erpnext.utils.edit_quality_record(frm, doctype, name);
		};
	}
	return events;
};

erpnext.utils.edit_quality_record = async function (frm, doctype, name) {
	const link_field = frm.doctype === "Item" ? "item_code" : "item_group";
	const doc = name
		? await frappe.db.get_doc(doctype, name)
		: { doctype, enabled: 1, apply_on: frm.doctype, [link_field]: frm.doc.name, events: [] };

	const dialog =
		doctype === "Quality Trigger" ? await make_trigger_dialog(doc) : make_periodic_check_dialog(doc);

	dialog.set_primary_action(__("Save"), (values) => save_quality_record(frm, dialog, doc, values));
	if (doc.name) {
		dialog.add_custom_action(__("Open Form"), () => frappe.set_route("Form", doctype, doc.name));
		dialog.add_custom_action(__("Delete"), () => delete_quality_record(frm, dialog, doc));
	}

	const owner = doc.apply_on === "Item" ? doc.item_code : doc.item_group;
	if (doc.apply_on !== frm.doctype || owner !== frm.doc.name) {
		dialog.set_alert(
			__("This rule belongs to {0} {1}. A change applies to every item it reaches.", [
				__(doc.apply_on),
				owner,
			]),
			"warning"
		);
	}
	dialog.show();
};

async function make_trigger_dialog(doc) {
	const registry = await frappe.xcall("erpnext.stock.services.quality_events.get_event_directions");
	const allowed_directions = (row) =>
		row.document_type === "Stock Entry"
			? registry.stock_entry_directions[row.stock_entry_type] || ["Inbound", "Outbound"]
			: registry.directions[row.document_type] || [];

	// the server checks the same rules on save; this only fills the obvious values
	const fill_event = function () {
		const row = this.doc;
		if (row.document_type !== "Stock Entry") row.stock_entry_type = "";
		const allowed = allowed_directions(row);
		if (allowed.length === 1) row.direction = allowed[0];
		else if (row.direction && !allowed.includes(row.direction)) row.direction = "";
		if (!row.action && row.direction) {
			row.action = row.direction === "Inbound" ? "Quarantine" : "Block";
		}
		dialog.fields_dict.events.grid.refresh();
	};

	const dialog = new frappe.ui.Dialog({
		title: doc.name ? doc.name : __("New Quality Trigger"),
		size: "extra-large",
		fields: [
			{ fieldname: "title", fieldtype: "Data", label: __("Title") },
			{ fieldtype: "Column Break" },
			{ fieldname: "enabled", fieldtype: "Check", label: __("Enabled") },
			{ fieldtype: "Section Break", label: __("Inspection") },
			{
				fieldname: "inspection_template",
				fieldtype: "Link",
				options: "Quality Inspection Template",
				label: __("Quality Inspection Template"),
				description: __("Blank uses the template of each item."),
			},
			{ fieldtype: "Column Break" },
			{
				fieldname: "inspection_basis",
				fieldtype: "Select",
				options: "Sample\nEach Quantity",
				label: __("Inspection Basis"),
				default: "Sample",
			},
			{
				fieldname: "sample_size",
				fieldtype: "Float",
				label: __("Sample Size"),
				depends_on: "eval:doc.inspection_basis == 'Sample'",
			},
			{
				fieldname: "sample_size_is_percentage",
				fieldtype: "Check",
				label: __("Sample Size Is Percentage"),
				depends_on: "eval:doc.inspection_basis == 'Sample'",
			},
			{ fieldtype: "Section Break", label: __("Inspect On") },
			{
				fieldname: "events",
				fieldtype: "Table",
				label: __("Inspect On"),
				in_place_edit: true,
				reqd: 1,
				data: (doc.events || []).map((event) => ({
					event_name: event.name,
					document_type: event.document_type,
					stock_entry_type: event.stock_entry_type,
					direction: event.direction,
					action: event.action,
				})),
				fields: [
					{ fieldname: "event_name", fieldtype: "Data", hidden: 1 },
					{
						fieldname: "document_type",
						fieldtype: "Select",
						label: __("Document"),
						options: ["", ...registry.documents].join("\n"),
						in_list_view: 1,
						reqd: 1,
						columns: 3,
						onchange: fill_event,
					},
					{
						fieldname: "stock_entry_type",
						fieldtype: "Link",
						label: __("Stock Entry Type"),
						options: "Stock Entry Type",
						in_list_view: 1,
						columns: 3,
						onchange: fill_event,
						get_query: () => ({
							filters: { purpose: ["!=", "Quality Control Release"] },
						}),
					},
					{
						fieldname: "direction",
						fieldtype: "Select",
						label: __("Direction"),
						options: "\nInbound\nOutbound",
						in_list_view: 1,
						columns: 2,
						onchange: fill_event,
					},
					{
						fieldname: "action",
						fieldtype: "Select",
						label: __("Action"),
						options: "\nQuarantine\nBlock\nWarn",
						in_list_view: 1,
						columns: 2,
					},
				],
			},
			{ fieldtype: "Section Break", label: __("Only When"), collapsible: 1 },
			{
				fieldname: "warehouses",
				fieldtype: "Table MultiSelect",
				options: "Quality Trigger Warehouse",
				label: __("Warehouses"),
				get_query: () => ({
					filters: { is_group: 0, warehouse_type: ["not in", ["Quality", "Rejected"]] },
				}),
			},
			{
				fieldname: "transfer_type",
				fieldtype: "Select",
				options: "\nExternal\nInternal Transfer",
				label: __("Transfer Type"),
			},
			{ fieldtype: "Column Break" },
			{
				fieldname: "suppliers",
				fieldtype: "Table MultiSelect",
				options: "Quality Trigger Supplier",
				label: __("Suppliers"),
				get_query: () => ({ filters: { disabled: 0 } }),
			},
			{
				fieldname: "customers",
				fieldtype: "Table MultiSelect",
				options: "Quality Trigger Customer",
				label: __("Customers"),
				get_query: () => ({ filters: { disabled: 0 } }),
			},
			{ fieldtype: "Section Break", label: __("Advanced"), collapsible: 1 },
			{ fieldname: "condition", fieldtype: "Code", options: "Python", label: __("Condition") },
		],
	});

	dialog.set_values(pick(doc, HEADER_FIELDS["Quality Trigger"]));
	return dialog;
}

function make_periodic_check_dialog(doc) {
	const dialog = new frappe.ui.Dialog({
		title: doc.name ? doc.name : __("New Periodic Quality Check"),
		fields: [
			{ fieldname: "title", fieldtype: "Data", label: __("Title") },
			{ fieldname: "enabled", fieldtype: "Check", label: __("Enabled") },
			{
				fieldname: "retest_interval_days",
				fieldtype: "Int",
				label: __("Re-test Every (Days)"),
				reqd: 1,
			},
			{
				fieldname: "inspection_template",
				fieldtype: "Link",
				options: "Quality Inspection Template",
				label: __("Quality Inspection Template"),
				description: __("Blank uses the template of each item."),
			},
			{ fieldname: "sample_size", fieldtype: "Float", label: __("Sample Size") },
			{
				fieldname: "sample_size_is_percentage",
				fieldtype: "Check",
				label: __("Sample Size Is Percentage"),
			},
		],
	});

	dialog.set_values(pick(doc, HEADER_FIELDS["Periodic Quality Check"]));
	return dialog;
}

const HEADER_FIELDS = {
	"Quality Trigger": [
		"title",
		"enabled",
		"inspection_template",
		"inspection_basis",
		"sample_size",
		"sample_size_is_percentage",
		"warehouses",
		"transfer_type",
		"suppliers",
		"customers",
		"condition",
	],
	"Periodic Quality Check": [
		"title",
		"enabled",
		"retest_interval_days",
		"inspection_template",
		"sample_size",
		"sample_size_is_percentage",
	],
};

function pick(doc, fieldnames) {
	return Object.fromEntries(fieldnames.map((fieldname) => [fieldname, doc[fieldname]]));
}

async function save_quality_record(frm, dialog, doc, values) {
	const record = { ...doc, ...pick(values, HEADER_FIELDS[doc.doctype]) };
	if (doc.doctype === "Quality Trigger") {
		// a row keeps its name only if it already exists, so a new row is inserted, not updated
		record.events = (values.events || [])
			.filter((row) => row.document_type)
			.map((row) => ({
				doctype: "Quality Trigger Event",
				...(row.event_name ? { name: row.event_name } : {}),
				document_type: row.document_type,
				stock_entry_type: row.stock_entry_type || null,
				direction: row.direction || null,
				action: row.action || null,
			}));
	}

	try {
		const saved = await frappe.xcall(doc.name ? "frappe.client.save" : "frappe.client.insert", {
			doc: record,
		});
		dialog.hide();
		frappe.show_alert({ message: __("{0} saved", [saved.name]), indicator: "green" });
		frm.reload_doc();
	} catch (e) {
		// the server already showed why it refused; keep the dialog open to fix it
	}
}

function delete_quality_record(frm, dialog, doc) {
	frappe.confirm(__("Delete {0}?", [doc.name]), async () => {
		await frappe.xcall("frappe.client.delete", { doctype: doc.doctype, name: doc.name });
		dialog.hide();
		frappe.show_alert({ message: __("{0} deleted", [doc.name]), indicator: "orange" });
		frm.reload_doc();
	});
}
