// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

const RF_STYLE = `
.frappe-control[data-fieldname="other_reason"] textarea,
.frappe-control[data-fieldname="rejection_reason"] textarea,
.frappe-control[data-fieldname="remarks"] textarea { height: 38px !important; min-height: 38px !important; }
`;

frappe.ui.form.on("Return Form", {
	setup(frm) {
		if (!document.getElementById("rf-style")) $("<style id='rf-style'>").text(RF_STYLE).appendTo("head");
		frm.set_query("sales_invoice", () => ({
			filters: { ...(frm.doc.customer ? { customer: frm.doc.customer } : {}), docstatus: 1, is_return: 0 },
		}));
		frm.set_query("delivery_note", () => ({
			filters: { ...(frm.doc.customer ? { customer: frm.doc.customer } : {}), docstatus: 1, is_return: 0 },
		}));
		frm.set_query("customer_address", () => ({
			query: "frappe.contacts.doctype.address.address.address_query",
			filters: { link_doctype: "Customer", link_name: frm.doc.customer },
		}));
	},

	refresh(frm) {
		render_approval_progress(frm);
		if (frm.is_new() && !frm.doc.company) frm.set_value("company", frappe.defaults.get_user_default("Company"));
		if (frm.doc.docstatus === 0 && !frm.is_new() && frm.doc.workflow_state !== "Approved") {
			if (frm.doc.delivery_note) {
				frm.add_custom_button(__("Delivery Note"), () => frm.trigger("fetch_items_dn"), __("Get Items From"));
			}
			if (frm.doc.sales_invoice) {
				frm.add_custom_button(__("Sales Invoice"), () => frm.trigger("fetch_items_si"), __("Get Items From"));
			}
		}
		if (frm.doc.workflow_state === "Approved") {
			if (frm.doc.delivery_note && !frm.doc.delivery_note_return) {
				frm.add_custom_button(
					__("Delivery Note Return"),
					() =>
						frappe.model.open_mapped_doc({
							method: "erpnext.selling.doctype.return_form.return_form.make_delivery_note_return",
							frm,
						}),
					__("Create")
				);
			}
			if (frm.doc.sales_invoice && !frm.doc.credit_note) {
				frm.add_custom_button(
					__("Credit Note"),
					() =>
						frappe.model.open_mapped_doc({
							method: "erpnext.selling.doctype.return_form.return_form.make_credit_note",
							frm,
						}),
					__("Create")
				);
			}
		}
	},

	customer(frm) {
		if (!frm.doc.customer) return;
		frappe.call({
			method: "frappe.contacts.doctype.address.address.get_default_address",
			args: { doctype: "Customer", name: frm.doc.customer },
		}).then((r) => r.message && frm.set_value("customer_address", r.message));
		frappe.db.get_value("Customer", frm.doc.customer, ["mobile_no"]).then((r) => {
			if (r.message && r.message.mobile_no) frm.set_value("contact_mobile", r.message.mobile_no);
		});
	},

	customer_address(frm) {
		if (!frm.doc.customer_address) return frm.set_value("address_display", "");
		frappe.call({
			method: "frappe.contacts.doctype.address.address.get_address_display",
			args: { address_dict: frm.doc.customer_address },
		}).then((r) => frm.set_value("address_display", (r.message || "").replace(/<br>/g, "\n").replace(/<[^>]+>/g, "")));
	},

	delivery_note(frm) {
		if (frm.doc.delivery_note) frm.trigger("fetch_items_dn");
	},

	before_workflow_action(frm) {
		// Rejecting: ask for the reason first, then store it before the workflow runs
		if (frm.selected_workflow_action === "Reject") {
			return new Promise((resolve, reject) => {
				frappe.dom.unfreeze();
				frappe.prompt(
					{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason for rejection"), reqd: 1 },
					(v) => {
						frappe.dom.freeze();
						const save = frm.is_dirty() ? frm.save() : Promise.resolve();
						save
							.then(() =>
								frappe.xcall("erpnext.selling.doctype.return_form.return_form.set_rejection_reason", {
									name: frm.doc.name,
									reason: v.reason,
								})
							)
							.then(resolve, () => {
								frappe.dom.unfreeze();
								reject();
							});
					},
					__("Reject request"),
					__("Reject")
				);
			});
		}
		// the workflow reloads the document from the database, so unsaved changes must be saved first
		if (frm.doc.docstatus === 0 && frm.is_dirty()) return frm.save();
	},

	sales_invoice(frm) {
		if (frm.doc.sales_invoice) frm.trigger("fetch_items_si");
	},

	fetch_items_dn(frm) {
		fetch_items(frm, "Delivery Note", frm.doc.delivery_note);
	},
	fetch_items_si(frm) {
		fetch_items(frm, "Sales Invoice", frm.doc.sales_invoice);
	},

});

async function fetch_items(frm, doctype, name) {
	const r = await frappe.call({
		method: "erpnext.selling.doctype.return_form.return_form.get_items_from_reference",
		args: { doctype, name },
	});
	const data = r.message;
	if (!data) return;
	const from_invoice = doctype === "Sales Invoice";

	// customer first (its own handler fills address/phone), then the invoice's own details on top
	if (data.customer && frm.doc.customer !== data.customer) await frm.set_value("customer", data.customer);
	const set = {};
	// from a delivery note everything is filled except the invoice number
	(from_invoice ? ["company", "delivery_note", "sales_invoice"] : ["company"]).forEach((k) => {
		if (data[k]) set[k] = data[k];
	});
	await frm.set_value(set);
	if (data.customer_address) await frm.set_value("customer_address", data.customer_address);
	if (data.contact_mobile) await frm.set_value("contact_mobile", data.contact_mobile);

	// delivery / driver details from the delivery note
	if (data.dispatch_date) {
		let row = (frm.doc.dispatch_details || [])[0];
		if (!row) row = frm.add_child("dispatch_details");
		Object.assign(row, {
			dispatch_date: data.dispatch_date,
			vehicle: data.vehicle || row.vehicle,
			vehicle_reg: data.vehicle_no || row.vehicle_reg,
			driver: data.driver || row.driver,
		});
		frm.refresh_field("dispatch_details");
		if (row.driver) frappe.model.set_value(row.doctype, row.name, "driver", row.driver);
	}

	frm.clear_table("items");
	(data.items || []).forEach((d) => frm.add_child("items", d));
	frm.refresh_field("items");
	recalc(frm);
	if (!data.items.length) frappe.msgprint(__("Nothing left to return on {0}.", [name]));
}

function recalc(frm) {
	let qty = 0, amt = 0;
	(frm.doc.items || []).forEach((r) => {
		r.amount = flt(r.qty) * flt(r.rate);
		qty += flt(r.qty);
		amt += r.amount;
	});
	frm.set_value({ total_qty: qty, total_amount: amt });
	frm.refresh_field("items");
}

frappe.ui.form.on("Return Form Item", {
	qty: (frm) => recalc(frm),
	rate: (frm) => recalc(frm),
	items_remove: (frm) => recalc(frm),
	item_code(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.item_code) return;
		frappe.db.get_value("Item", row.item_code, ["stock_uom", "standard_rate"]).then((r) => {
			if (!r.message) return;
			if (!row.uom) frappe.model.set_value(cdt, cdn, "uom", r.message.stock_uom);
			if (!row.rate) frappe.model.set_value(cdt, cdn, "rate", r.message.standard_rate || 0);
		});
	},
});

frappe.ui.form.on("Return Form Dispatch", {
	vehicle(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.vehicle || row.driver) return;
		frappe
			.xcall("erpnext.selling.doctype.return_form.return_form.get_driver_for_vehicle", { vehicle: row.vehicle })
			.then((d) => d && frappe.model.set_value(cdt, cdn, "driver", d));
	},
	driver_signature(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row.driver_signature && !row.return_datetime) frappe.model.set_value(cdt, cdn, "return_datetime", frappe.datetime.now_datetime());
	},
});


// Who has approved, who has not, and who is still waiting for the step before them.
function render_approval_progress(frm) {
	const field = frm.fields_dict.approval_progress;
	if (!field) return;
	const d = frm.doc;
	const steps = [
		{ key: "sp", role: "Store Person" },
		{ key: "sm", role: "Store Manager" },
		{ key: "cfo", role: "CFO" },
	];
	const rejected = steps.some((s) => d[`${s.key}_status`] === "Rejected");
	let blocked = false;
	const cards = steps.map((s) => {
		let status = d[`${s.key}_status`] || "Pending";
		let label, color;
		if (status === "Approved") [label, color] = [__("Approved"), "green"];
		else if (status === "Rejected") [label, color] = [__("Rejected"), "red"];
		else if (blocked || rejected) [label, color] = [rejected ? __("Not reached") : __("Waiting"), "gray"];
		else [label, color] = [__("Pending"), "orange"];
		if (status !== "Approved") blocked = true;
		const who = d[`${s.key}_by`] ? frappe.user.full_name(d[`${s.key}_by`]) : "";
		const when = d[`${s.key}_on`] ? frappe.datetime.str_to_user(d[`${s.key}_on`]) : "";
		return `<div style="flex:1;min-width:160px;border:1px solid var(--border-color);border-radius:8px;padding:10px 12px">
			<div class="text-muted small">${__(s.role)}</div>
			<div style="margin:4px 0"><span class="indicator-pill ${color}">${label}</span></div>
			<div class="small">${frappe.utils.escape_html(who)}</div>
			<div class="text-muted small">${frappe.utils.escape_html(when)}</div>
		</div>`;
	});
	field.$wrapper.html(`<div style="display:flex;gap:12px;flex-wrap:wrap">${cards.join("")}</div>`);
}
