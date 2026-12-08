// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.ui.form.on("Customer", {
	restrict_to_companies(frm) {
		if (!frm.doc.restrict_to_companies) {
			frm.set_value("allowed_companies", []);
		}
	},

	setup: function (frm) {
		frm.set_query("allowed_companies", () => ({
			query: "erpnext.stock.doctype.company_restriction.company_restriction.company_query",
		}));
		frm.custom_make_buttons = {
			Opportunity: "Opportunity",
			Quotation: "Quotation",
			"Sales Order": "Sales Order",
			"Pricing Rule": "Pricing Rule",
			"Payment Entry": "Payment Entry",
		};
		frm.make_methods = {
			Quotation: () =>
				frappe.model.open_mapped_doc({
					method: "erpnext.selling.doctype.customer.mapper.make_quotation",
					frm: frm,
				}),
			"Sales Order": () =>
				frappe.model.with_doctype("Sales Order", function () {
					var so = frappe.model.get_new_doc("Sales Order");
					so.customer = frm.doc.name; // Set the current customer as the SO customer
					frappe.set_route("Form", "Sales Order", so.name);
				}),
			Opportunity: () =>
				frappe.model.open_mapped_doc({
					method: "erpnext.selling.doctype.customer.mapper.make_opportunity",
					frm: frm,
				}),
			"Payment Entry": () =>
				frappe.model.open_mapped_doc({
					method: "erpnext.selling.doctype.customer.mapper.make_payment_entry",
					frm: frm,
				}),
			"Pricing Rule": () => frm.trigger("make_pricing_rule"),
			"Bank Account": () => erpnext.utils.make_bank_account(frm.doc.doctype, frm.doc.name),
		};

		frm.add_fetch("lead_name", "company_name", "customer_name");
		frm.add_fetch("default_sales_partner", "commission_rate", "default_commission_rate");
		frm.set_query("default_price_list", () => ({ filters: { selling: 1 } }));
		frm.set_query("account", "accounts", function (doc, cdt, cdn) {
			let d = locals[cdt][cdn];
			return {
				filters: {
					account_type: "Receivable",
					root_type: "Asset",
					company: d.company,
					is_group: 0,
					account_currency: erpnext.utils.get_party_account_currency(doc, d.company),
				},
			};
		});

		frm.set_query("advance_account", "accounts", function (doc, cdt, cdn) {
			let d = locals[cdt][cdn];
			return {
				query: "erpnext.controllers.queries.get_party_advance_accounts",
				filters: {
					party_type: doc.doctype,
					company: d.company,
					account: d.account,
					party_currency: doc.default_currency,
				},
			};
		});

		if (frm.doc.__islocal == 1) {
			frm.set_value("represents_company", "");
		}

		frm.set_query("customer_primary_contact", function (doc) {
			return {
				query: "erpnext.selling.doctype.customer.customer.get_customer_primary",
				filters: {
					customer: doc.name,
					type: "Contact",
				},
			};
		});

		frm.set_query("customer_primary_address", function (doc) {
			return {
				query: "erpnext.selling.doctype.customer.customer.get_customer_primary",
				filters: {
					customer: doc.name,
					type: "Address",
				},
			};
		});

		frm.set_query("default_bank_account", function () {
			return {
				filters: {
					is_company_account: 1,
				},
			};
		});

		frm.set_query("user", "portal_users", function () {
			return {
				filters: {
					ignore_user_type: true,
				},
			};
		});
	},
	customer_primary_address: function (frm) {
		if (frm.doc.customer_primary_address) {
			frappe.call({
				type: "GET",
				method: "frappe.contacts.doctype.address.address.get_address_display",
				args: {
					address_dict: frm.doc.customer_primary_address,
				},
				callback: function (r) {
					frm.set_value("primary_address", frappe.utils.html2text(r.message));
				},
			});
		}
		if (!frm.doc.customer_primary_address) {
			frm.set_value("primary_address", "");
		}
	},

	is_internal_customer: function (frm) {
		if (frm.doc.is_internal_customer == 1) {
			frm.toggle_reqd("represents_company", true);
		} else {
			frm.toggle_reqd("represents_company", false);
		}
	},

	customer_primary_contact: function (frm) {
		if (!frm.doc.customer_primary_contact) {
			frm.set_value("mobile_no", "");
			frm.set_value("email_id", "");
		}
	},

	loyalty_program: function (frm) {
		if (frm.doc.loyalty_program) {
			frm.set_value("loyalty_program_tier", null);
		}
	},

	refresh: function (frm) {
		if (frappe.defaults.get_default("cust_master_name") != "Naming Series") {
			frm.toggle_display("naming_series", false);
		} else {
			erpnext.toggle_naming_series(frm);
		}

		if (!frm.doc.__islocal) {
			frappe.contacts.render_address_and_contact(frm);

			// custom buttons

			frm.add_custom_button(
				__("Accounts Receivable"),
				function () {
					frappe.set_route("query-report", "Accounts Receivable", {
						party_type: "Customer",
						party: frm.doc.name,
					});
				},
				__("View")
			);

			frm.add_custom_button(
				__("Accounting Ledger"),
				function () {
					frappe.set_route("query-report", "General Ledger", {
						party_type: "Customer",
						party: frm.doc.name,
						party_name: frm.doc.customer_name,
					});
				},
				__("View")
			);

			for (const doctype in frm.make_methods) {
				frm.add_custom_button(__(doctype), frm.make_methods[doctype], __("Create"));
			}

			if (frm.doc.customer_group) {
				frm.add_custom_button(
					__("Get Customer Group Details"),
					function () {
						frm.trigger("get_customer_group_details");
					},
					__("Actions")
				);
			}

			if (
				cint(frappe.defaults.get_default("enable_common_party_accounting")) &&
				frappe.model.can_create("Party Link")
			) {
				frm.add_custom_button(
					__("Link with Supplier"),
					function () {
						frm.trigger("show_party_link_dialog");
					},
					__("Actions")
				);
			}

			frm.trigger("add_loyalty_points_indicators");
			frm.trigger("show_loyalty_overview");

			frm.trigger("render_items_tab");
		} else {
			frappe.contacts.clear_address_and_contact(frm);
		}

		let grid = frm.get_field("sales_team")?.grid;
		if (grid) {
			grid.set_column_disp("allocated_amount", false);
			grid.set_column_disp("incentives", false);
		}

		frm.set_query("customer_group", () => {
			return {
				filters: {
					is_group: 0,
				},
			};
		});

		frm.set_query("territory", () => {
			return {
				filters: {
					is_group: 0,
				},
			};
		});
	},
	validate: function (frm) {
		if (frm.doc.lead_name) frappe.model.clear_doc("Lead", frm.doc.lead_name);
	},

	async show_loyalty_overview(frm) {
		const wrapper = frm.fields_dict.loyalty_overview_html.$wrapper;
		wrapper.empty();

		const { message } = await frappe.call({
			method: "erpnext.accounts.doctype.loyalty_program.customer_overview.get_customer_loyalty",
			args: { customer: frm.doc.name },
		});
		if (!message?.length) {
			wrapper.html(`<p class="text-muted">${__("No loyalty program or points yet.")}</p>`);
			return;
		}

		message.forEach((program) => {
			$(get_loyalty_program_html(program))
				.appendTo(wrapper)
				.find("a.loyalty-statement")
				.on("click", () => {
					frappe.set_route("query-report", "Loyalty Points Statement", {
						customer: frm.doc.name,
						company: program.company,
						loyalty_program: program.loyalty_program,
					});
				});
		});
	},

	add_loyalty_points_indicators(frm) {
		const rows = (frm.doc.__onload?.dashboard_info || []).flatMap((info) =>
			(info.loyalty_programs || []).map((row) => ({ ...row, company: info.company }))
		);
		const show_company = new Set(rows.map((row) => row.company)).size > 1;

		rows.forEach((row) => {
			const is_current = row.loyalty_program === frm.doc.loyalty_program;
			let label;
			if (rows.length === 1 && is_current) {
				label = __("Loyalty Points: {0}", [row.loyalty_points]);
			} else if (show_company) {
				label = __("Loyalty Points ({0}, {1}): {2}", [
					row.loyalty_program,
					row.company,
					row.loyalty_points,
				]);
			} else {
				label = __("Loyalty Points ({0}): {1}", [row.loyalty_program, row.loyalty_points]);
			}
			// points of a former program cannot be redeemed
			frm.dashboard.add_indicator(label, is_current ? "blue" : "gray");
		});
	},

	render_items_tab(frm) {
		frm.party_items ??= new erpnext.PartyItems(frm, {
			party_type: "Customer",
			order_doctype: "Sales Order",
			labels: {
				frequent_description: __("The items this customer orders most often."),
				frequent_empty: __("No sales orders from this customer yet."),
				orders_title: __("Submitted sales orders that include this item"),
				section_title: __("Customer Specific Items"),
				add_title: __("Add Customer Specific Item"),
				allowed_description: __("When selling to this customer, only these items can be selected."),
				allowed_empty: __("No limits set. Every item can be sold to this customer."),
				first_rule_note: __(
					"After this, only items in Customer Specific Items can be sold to this customer."
				),
				item_hint: __("Items this customer orders most often are listed first."),
			},
		});
		frm.party_items.refresh();
	},

	on_tab_change(frm) {
		frm.party_items?.show();
	},

	get_customer_group_details: function (frm) {
		frappe.call({
			method: "get_customer_group_details",
			doc: frm.doc,
			callback: function () {
				frm.refresh();
			},
		});
	},
	show_party_link_dialog: function (frm) {
		const dialog = new frappe.ui.Dialog({
			title: __("Select a Supplier"),
			fields: [
				{
					fieldtype: "Link",
					label: __("Supplier"),
					options: "Supplier",
					fieldname: "supplier",
					reqd: 1,
				},
			],
			primary_action: function ({ supplier }) {
				frappe.call({
					method: "erpnext.accounts.doctype.party_link.party_link.create_party_link",
					args: {
						primary_role: "Customer",
						primary_party: frm.doc.name,
						secondary_party: supplier,
					},
					freeze: true,
					callback: function () {
						dialog.hide();
						frappe.msgprint({
							message: __("Successfully linked to Supplier"),
							alert: true,
						});
					},
					error: function () {
						dialog.hide();
						frappe.msgprint({
							message: __("Linking to Supplier failed. Please try again."),
							title: __("Linking Failed"),
							indicator: "red",
						});
					},
				});
			},
			primary_action_label: __("Create Link"),
		});
		dialog.show();
	},
	make_pricing_rule: function (frm) {
		frappe.new_doc("Pricing Rule", {
			applicable_for: "Customer",
			customer: frm.doc.name,
			selling: 1,
		});
	},
});

function get_loyalty_program_html(program) {
	const number = (value) => format_number(value, null, 0);
	const escape = (value) => frappe.utils.escape_html(value);
	const summary = [
		__("{0} points ({1})", [number(program.points), format_currency(program.value, program.currency)]),
	];
	if (program.tier) summary.push(escape(program.tier));
	if (program.next_tier) {
		const amount = format_currency(program.amount_to_next_tier, program.currency);
		summary.push(__("{0} to {1}", [amount, escape(program.next_tier)]));
	}

	const schedule = program.expiry_schedule
		.map(
			(row) => `<tr>
				<td>${frappe.datetime.str_to_user(row.expiry_date)}</td>
				<td class="text-right">${number(row.points)}</td>
			</tr>`
		)
		.join("");

	return `<div class="mb-4">
		<h5>${escape(program.loyalty_program)} · ${escape(program.company)}</h5>
		<p>${summary.join(" · ")}</p>
		${
			schedule
				? `<table class="table table-bordered table-sm">
					<thead><tr><th>${__("Expiry Date")}</th><th class="text-right">${__("Points")}</th></tr></thead>
					<tbody>${schedule}</tbody>
				</table>`
				: ""
		}
		<a class="loyalty-statement">${__("Loyalty Points Statement")}</a>
	</div>`;
}
