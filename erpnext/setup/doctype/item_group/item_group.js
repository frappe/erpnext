// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.ui.form.on("Item Group", {
	onload: function (frm) {
		frm.set_query("stock_entry_type", "quality_triggers", function () {
			// a Quality Control Release is the outcome of an inspection, not a
			// movement that can trigger one
			return { filters: { purpose: ["!=", "Quality Control Release"] } };
		});

		frm.set_query("applicable_warehouse", "quality_triggers", function () {
			// triggers scope to real, ordinary warehouses — quarantine and reject
			// destinations are reached by the machinery, not by configuration
			return {
				filters: {
					is_group: 0,
					warehouse_type: ["not in", ["Quality", "Rejected"]],
				},
			};
		});

		frm.set_query("supplier", "quality_triggers", function () {
			return { filters: { disabled: 0 } };
		});

		frm.set_query("customer", "quality_triggers", function () {
			return { filters: { disabled: 0 } };
		});

		frm.list_route = "Tree/Item Group";
		frm.set_df_property(
			"item_group_defaults",
			"description",
			__(
				"All populated defaults are copied to items without Item Defaults. Group changes do not replace copied values. Empty defaults still inherit."
			)
		);

		//get query select item group
		frm.fields_dict["parent_item_group"].get_query = function (doc, cdt, cdn) {
			return {
				filters: [
					["Item Group", "is_group", "=", 1],
					["Item Group", "name", "!=", doc.item_group_name],
				],
			};
		};
		frm.fields_dict["item_group_defaults"].grid.get_field("default_discount_account").get_query =
			function (doc, cdt, cdn) {
				const row = locals[cdt][cdn];
				return {
					filters: {
						report_type: "Profit and Loss",
						company: row.company,
						is_group: 0,
					},
				};
			};
		frm.fields_dict["item_group_defaults"].grid.get_field("expense_account").get_query = function (
			doc,
			cdt,
			cdn
		) {
			const row = locals[cdt][cdn];
			return {
				query: "erpnext.controllers.queries.get_expense_account",
				filters: { company: row.company },
			};
		};
		frm.fields_dict["item_group_defaults"].grid.get_field("income_account").get_query = function (
			doc,
			cdt,
			cdn
		) {
			const row = locals[cdt][cdn];
			return {
				query: "erpnext.controllers.queries.get_income_account",
				filters: { company: row.company },
			};
		};

		frm.fields_dict["item_group_defaults"].grid.get_field("buying_cost_center").get_query = function (
			doc,
			cdt,
			cdn
		) {
			const row = locals[cdt][cdn];
			return {
				filters: {
					is_group: 0,
					company: row.company,
				},
			};
		};

		frm.fields_dict["item_group_defaults"].grid.get_field("selling_cost_center").get_query = function (
			doc,
			cdt,
			cdn
		) {
			const row = locals[cdt][cdn];
			return {
				filters: {
					is_group: 0,
					company: row.company,
				},
			};
		};

		frm.set_query("default_warehouse", "item_group_defaults", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn];
			return {
				filters: { company: row.company, is_group: 0 },
			};
		});

		frm.set_query("default_inventory_account", "item_group_defaults", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn];
			return {
				filters: { company: row.company, account_type: "Stock", is_group: 0 },
			};
		});

		frm.set_query("default_provisional_account", "item_group_defaults", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn];
			return {
				filters: {
					company: row.company,
					root_type: ["in", ["Liability", "Asset"]],
					is_group: 0,
				},
			};
		});

		[
			"purchase_expense_account",
			"purchase_expense_contra_account",
			"default_cogs_account",
			"expenses_added_to_stock_account",
			"expenses_added_to_stock_contra_account",
		].forEach((field) => {
			frm.fields_dict["item_group_defaults"].grid.get_field(field).get_query = function (
				doc,
				cdt,
				cdn
			) {
				const row = locals[cdt][cdn];
				return {
					filters: {
						root_type: "Expense",
						company: row.company,
						is_group: 0,
					},
				};
			};
		});
	},

	refresh: function (frm) {
		frm.trigger("set_root_readonly");
		frm.add_custom_button(__("Item Group Tree"), function () {
			frappe.set_route("Tree", "Item Group");
		});

		if (!frm.is_new()) {
			frm.add_custom_button(__("Items"), function () {
				frappe.set_route("List", "Item", { item_group: frm.doc.name });
			});
			erpnext.utils.render_quality_checks(frm);
		}
	},

	set_root_readonly: function (frm) {
		// read-only for root item group
		frm.set_intro("");
		if (!frm.doc.parent_item_group && !frm.doc.__islocal) {
			frm.set_read_only();
			frm.set_intro(__("This is a root item group and cannot be edited."), true);
		}
	},

	page_name: frappe.utils.warn_page_name_change,
});

frappe.ui.form.on("Item Default", {
	form_render: function (frm, cdt, cdn) {
		if (!frm.fields_dict["item_group_defaults"]) return;

		const row = locals[cdt][cdn];
		if (!row || !row.company) {
			Object.values(COMPANY_DEFAULTS_TO_VF).forEach((vf) => frappe.model.set_value(cdt, cdn, vf, ""));
			return;
		}

		setTimeout(() => {
			const $grid_row = frm.fields_dict["item_group_defaults"].grid.wrapper.find(
				`.grid-row[data-name="${cdn}"]`
			);
			$grid_row.find(".column-label").eq(1).text(__("Item Group Override"));
		}, 50);

		const $grid_row = frm.fields_dict["item_group_defaults"].grid.wrapper.find(
			`.grid-row[data-name="${cdn}"]`
		);

		if (!$grid_row.find(".item-defaults-desc").length) {
			$grid_row.find(".grid-form-body").prepend(`
				<div class="row">
					<div class="col-xs-12">
						<div class="item-defaults-desc" style="
							background: var(--control-bg);
							border-radius: var(--border-radius-sm);
							padding: 6px 6px 8px 14px;
							color: var(--text-muted);
						">
							${__(
								"Left column shows system-level defaults (Company / Stock Settings). Right column is where you set overrides for this item group."
							)}
						</div>
					</div>
				</div>
			`);
		}

		populate_item_group_company_defaults(frm, cdt, cdn, row);
	},

	company: function (frm, cdt, cdn) {
		if (!frm.fields_dict["item_group_defaults"]) return;

		const row = locals[cdt][cdn];
		if (!row || !row.company) {
			Object.values(COMPANY_DEFAULTS_TO_VF).forEach((vf) => frappe.model.set_value(cdt, cdn, vf, ""));
			return;
		}

		populate_item_group_company_defaults(frm, cdt, cdn, row);
	},
});

const COMPANY_DEFAULTS_TO_VF = {
	default_warehouse: "vf_default_warehouse",
	default_inventory_account: "vf_default_inventory_account",
	buying_cost_center: "vf_buying_cost_center",
	selling_cost_center: "vf_selling_cost_center",
	expense_account: "vf_expense_account",
	income_account: "vf_income_account",
	default_provisional_account: "vf_default_provisional_account",
	purchase_expense_account: "vf_purchase_expense_account",
	default_cogs_account: "vf_default_cogs_account",
	deferred_expense_account: "vf_deferred_expense_account",
	deferred_revenue_account: "vf_deferred_revenue_account",
	default_price_list: "vf_default_price_list",
	default_discount_account: "vf_default_discount_account",
	default_supplier: "vf_default_supplier",
	purchase_expense_contra_account: "vf_purchase_expense_contra_account",
	expenses_added_to_stock_account: "vf_expenses_added_to_stock_account",
	expenses_added_to_stock_contra_account: "vf_expenses_added_to_stock_contra_account",
};

const FIELD_DEFAULT_SOURCE = {
	default_warehouse: "Company",
	default_inventory_account: "Company",
	buying_cost_center: "Company",
	selling_cost_center: "Company",
	expense_account: "Company",
	income_account: "Company",
	default_provisional_account: "Company",
	purchase_expense_account: "Company",
	default_cogs_account: "Company",
	deferred_expense_account: "Company",
	deferred_revenue_account: "Company",
	default_price_list: null,
	default_discount_account: "Company",
	default_supplier: null,
	purchase_expense_contra_account: "Company",
	expenses_added_to_stock_account: "Company",
	expenses_added_to_stock_contra_account: "Company",
};

function populate_item_group_company_defaults(frm, cdt, cdn, row) {
	const company = row.company;

	frappe.call({
		method: "erpnext.setup.doctype.item_group.item_group.get_company_resolved_defaults",
		type: "GET",
		args: { company: company },
		freeze: false,
		callback: function (r) {
			if (!r.message) return;

			const current_row = locals[cdt][cdn];
			if (!current_row || current_row.company !== company) return;

			const defaults = r.message;

			Object.entries(COMPANY_DEFAULTS_TO_VF).forEach(([key, vf_field]) => {
				frappe.model.set_value(cdt, cdn, vf_field, defaults[key] || "—");
			});

			setTimeout(() => update_item_group_vf_labels(frm, cdn, defaults), 50);
		},
	});
}

function update_item_group_vf_labels(frm, cdn, defaults) {
	const $grid_row = frm.fields_dict["item_group_defaults"].grid.wrapper.find(
		`.grid-row[data-name="${cdn}"]`
	);
	if (!$grid_row.length) return;

	Object.entries(COMPANY_DEFAULTS_TO_VF).forEach(([key, vf_field]) => {
		const $label = $grid_row.find(`[data-fieldname="${vf_field}"]`).find(".control-label, label").first();
		if (!$label.length) return;

		if (!$label.data("base-label")) {
			$label.data("base-label", $label.text().trim());
		}
		const base = $label.data("base-label");

		const source = FIELD_DEFAULT_SOURCE[key];
		$label.text(source ? `${base} (${__(source)})` : base);
	});
}

function enforce_trigger_warehouse_role(cdt, cdn) {
	// snap the role to the only valid direction for the combination; the
	// server-side matrix remains the validating authority
	const row = locals[cdt][cdn];
	const single_direction = {
		"Purchase Receipt": "Inbound",
		"Purchase Invoice": "Inbound",
		"Subcontracting Receipt": "Inbound",
		"Goods Inward Note": "Inbound",
	};

	const snap = (role) => {
		if (role && row.warehouse_role !== role) {
			frappe.model.set_value(cdt, cdn, "warehouse_role", role);
			frappe.show_alert({
				message: __("Warehouse Role set to {0} — the only valid direction here.", [__(role)]),
				indicator: "blue",
			});
		}
	};

	if (single_direction[row.document_type]) {
		snap(single_direction[row.document_type]);
		return;
	}

	if (row.document_type === "Stock Entry" && row.stock_entry_type) {
		frappe.db.get_value("Stock Entry Type", row.stock_entry_type, "purpose").then((r) => {
			snap(
				{
					"Material Receipt": "Inbound",
					"Material Issue": "Outbound",
					"Material Consumption for Manufacture": "Outbound",
					"Send to Subcontractor": "Outbound",
					"Receive from Customer": "Inbound",
					"Subcontracting Return": "Inbound",
					"Subcontracting Delivery": "Outbound",
					"Return Raw Material to Customer": "Outbound",
				}[r.message?.purpose]
			);
		});
	}
}

frappe.ui.form.on("Item Quality Trigger", {
	document_type(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		let role = null;
		if (["Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"].includes(row.document_type)) {
			role = "Inbound"; // the only valid direction
		} else if (["Delivery Note", "Sales Invoice"].includes(row.document_type)) {
			role = "Outbound"; // the default; Inbound inspects the customer return
		}
		frappe.model.set_value(cdt, cdn, "warehouse_role", role);
	},

	stock_entry_type(frm, cdt, cdn) {
		enforce_trigger_warehouse_role(cdt, cdn);
	},

	warehouse_role(frm, cdt, cdn) {
		enforce_trigger_warehouse_role(cdt, cdn);
	},
});
