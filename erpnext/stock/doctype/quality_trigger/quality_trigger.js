// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Quality Trigger", {
	setup(frm) {
		// a Quality Control Release is the outcome of an inspection, not a movement that triggers one
		frm.set_query("stock_entry_type", "events", () => ({
			filters: { purpose: ["!=", "Quality Control Release"] },
		}));
		// quarantine and reject warehouses are reached by the release flow, not named by a rule
		frm.set_query("warehouse", "warehouses", () => ({
			filters: { is_group: 0, warehouse_type: ["not in", ["Quality", "Rejected"]] },
		}));
		frm.set_query("supplier", "suppliers", () => ({ filters: { disabled: 0 } }));
		frm.set_query("customer", "customers", () => ({ filters: { disabled: 0 } }));
	},
	onload(frm) {
		load_registry(frm);
	},
	refresh(frm) {
		load_registry(frm).then(() => {
			apply_all_rows(frm);
			toggle_filters(frm);
			set_intro(frm);
		});
	},
	apply_on: set_intro,
	inspection_template: set_intro,
	events_add(frm, cdt, cdn) {
		load_registry(frm).then(() => {
			apply_row(frm, locals[cdt][cdn]);
			refresh_rows(frm);
			toggle_filters(frm);
			set_intro(frm);
		});
	},
	events_remove(frm) {
		toggle_filters(frm);
		set_intro(frm);
	},
});

frappe.ui.form.on("Quality Trigger Event", {
	document_type(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		row.direction = null;
		row.action = null;
		load_registry(frm).then(() => {
			apply_row(frm, row);
			refresh_rows(frm);
			toggle_filters(frm);
			set_intro(frm);
		});
	},
	stock_entry_type(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		row.direction = null;
		row.action = null;
		load_registry(frm).then(() => {
			apply_row(frm, row);
			refresh_rows(frm);
		});
	},
	direction(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.action && row.direction) {
			row.action = default_action(row.direction);
			refresh_rows(frm);
		}
	},
	action: set_intro,
});

function load_registry(frm) {
	if (!frm.quality_event_registry) {
		frm.quality_event_registry = frappe
			.xcall("erpnext.stock.services.quality_events.get_event_directions")
			.then((registry) => {
				const df = frappe.meta.get_docfield("Quality Trigger Event", "document_type");
				df.options = registry.documents.join("\n");
				frm.quality_event_registry_value = registry;
				return registry;
			});
	}
	return frm.quality_event_registry;
}

function allowed_directions(registry, row) {
	if (row.document_type === "Stock Entry") {
		if (!row.stock_entry_type) return ["Inbound", "Outbound"];
		return registry.stock_entry_directions[row.stock_entry_type] || ["Inbound", "Outbound"];
	}
	return registry.directions[row.document_type] || ["Inbound", "Outbound"];
}

function default_action(direction) {
	return direction === "Outbound" ? "Block" : "Quarantine";
}

function apply_all_rows(frm) {
	const registry = frm.quality_event_registry_value;
	if (!registry) return;
	(frm.doc.events || []).forEach((row) => apply_row(frm, row, registry));
	refresh_rows(frm);
}

function apply_row(frm, row, registry) {
	registry = registry || frm.quality_event_registry_value;
	if (!registry || !row.document_type) return;

	const allowed = allowed_directions(registry, row);
	if (allowed.length === 1) {
		row.direction = allowed[0];
	} else if (row.direction && !allowed.includes(row.direction)) {
		row.direction = null;
	}
	if (!row.action && row.direction) row.action = default_action(row.direction);
}

function refresh_rows(frm) {
	frm.refresh_field("events");
	const registry = frm.quality_event_registry_value;
	if (!registry) return;
	const grid = frm.fields_dict.events?.grid;
	(frm.doc.events || []).forEach((row) => {
		const locked = row.document_type && allowed_directions(registry, row).length === 1;
		const grid_row = grid?.grid_rows_by_docname?.[row.name];
		if (grid_row) grid_row.toggle_editable("direction", !locked);
	});
}

function toggle_filters(frm) {
	const registry = frm.quality_event_registry_value;
	if (!registry) return;
	const documents = (frm.doc.events || []).map((row) => row.document_type);
	const applies = (filter) => documents.some((document) => registry.filters[document]?.[filter]);
	frm.toggle_display("suppliers", applies("supplier"));
	frm.toggle_display("customers", applies("customer"));
	frm.toggle_display("transfer_type", applies("transfer_type"));
}

function set_intro(frm) {
	const registry = frm.quality_event_registry_value;
	if (!registry) return;

	const groups = {};
	(frm.doc.events || []).forEach((row) => {
		if (!row.document_type || !row.action) return;
		const document = row.stock_entry_type
			? `${row.document_type} (${row.stock_entry_type})`
			: row.document_type;
		const action = row.action.toLowerCase();
		(groups[action] = groups[action] || []).push(document);
	});

	const parts = Object.entries(groups).map(
		([action, documents]) => `${action} on ${frappe.utils.comma_and(documents)}`
	);
	if (!parts.length) return;

	const item = frm.doc.item_code || frm.doc.item_group;
	const template = frm.doc.inspection_template ? ` with "${frm.doc.inspection_template}"` : "";
	const subject = item ? `Inspect ${item}` : "Inspect";
	frm.set_intro(`${subject}${template}: ${parts.join(", ")}.`);
}
