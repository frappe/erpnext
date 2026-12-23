// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

// The Quality Triggers table on Item and Item Group.

function setup_quality_trigger_queries(frm) {
	// a Quality Control Release is the outcome of an inspection, not a movement that triggers one
	frm.set_query("stock_entry_type", "quality_triggers", () => ({
		filters: { purpose: ["!=", "Quality Control Release"] },
	}));
	// quarantine and reject warehouses are reached by the release flow, not named by a rule
	frm.set_query("warehouse", "quality_triggers", () => ({
		filters: { is_group: 0, warehouse_type: ["not in", ["Quality", "Rejected"]] },
	}));
	frm.set_query("supplier", "quality_triggers", () => ({ filters: { disabled: 0 } }));
	frm.set_query("customer", "quality_triggers", () => ({ filters: { disabled: 0 } }));
}

frappe.ui.form.on("Item", { setup: setup_quality_trigger_queries });
frappe.ui.form.on("Item Group", { setup: setup_quality_trigger_queries });

let quality_event_registry;

function load_quality_event_registry() {
	quality_event_registry =
		quality_event_registry || frappe.xcall("erpnext.stock.services.quality_events.get_event_directions");
	return quality_event_registry;
}

function allowed_directions(registry, row) {
	if (row.document_type === "Stock Entry") {
		return registry.stock_entry_directions[row.stock_entry_type] || ["Inbound", "Outbound"];
	}
	return registry.directions[row.document_type] || ["Inbound", "Outbound"];
}

function default_action(direction) {
	return direction === "Outbound" ? "Block" : "Quarantine";
}

// the server checks the same rules on save; this only fills the obvious values
async function fill_trigger_row(cdt, cdn) {
	const registry = await load_quality_event_registry();
	const row = locals[cdt][cdn];
	if (!row?.document_type) return;

	const filters = registry.filters[row.document_type] || {};
	const updates = {};
	if (!filters.supplier && row.supplier) updates.supplier = null;
	if (!filters.customer && row.customer) updates.customer = null;
	if (!filters.transfer_type && row.transfer_type) updates.transfer_type = null;
	if (row.document_type !== "Stock Entry" && row.stock_entry_type) updates.stock_entry_type = null;

	const allowed = allowed_directions(registry, row);
	let direction = row.direction;
	if (allowed.length === 1) {
		direction = allowed[0];
	} else if (direction && !allowed.includes(direction)) {
		direction = null;
	}
	if (direction !== row.direction) updates.direction = direction;
	if (direction && !row.action) updates.action = default_action(direction);

	if (Object.keys(updates).length) await frappe.model.set_value(cdt, cdn, updates);
}

frappe.ui.form.on("Item Quality Trigger", {
	async document_type(frm, cdt, cdn) {
		await frappe.model.set_value(cdt, cdn, { direction: null, action: null });
		await fill_trigger_row(cdt, cdn);
	},
	async stock_entry_type(frm, cdt, cdn) {
		await frappe.model.set_value(cdt, cdn, { direction: null, action: null });
		await fill_trigger_row(cdt, cdn);
	},
	direction(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row.direction && !row.action) {
			frappe.model.set_value(cdt, cdn, "action", default_action(row.direction));
		}
	},
});
