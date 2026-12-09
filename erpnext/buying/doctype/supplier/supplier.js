// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.ui.form.on("Supplier", {
	restrict_to_companies(frm) {
		if (!frm.doc.restrict_to_companies) {
			frm.set_value("allowed_companies", []);
		}
	},

	setup: function (frm) {
		frm.set_query("allowed_companies", () => ({
			query: "erpnext.stock.doctype.company_restriction.company_restriction.company_query",
		}));
		frm.set_query("default_price_list", { buying: 1 });
		if (frm.doc.__islocal == 1) {
			frm.set_value("represents_company", "");
		}
		frm.set_query("account", "accounts", function (doc, cdt, cdn) {
			let d = locals[cdt][cdn];
			return {
				filters: {
					account_type: "Payable",
					root_type: "Liability",
					company: d.company,
					is_group: 0,
					account_currency: erpnext.utils.get_party_account_currency(doc, d.company),
				},
			};
		});

		frm.set_query("advance_account", "accounts", function (doc, cdt, cdn) {
			let d = locals[cdt][cdn];
			return {
				filters: {
					account_type: "Payable",
					root_type: "Asset",
					company: d.company,
					is_group: 0,
					account_currency: ["in", erpnext.utils.get_party_advance_account_currencies(frm, d)],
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

		frm.set_query("supplier_primary_contact", function (doc) {
			return {
				query: "erpnext.buying.doctype.supplier.supplier.get_supplier_primary",
				filters: {
					supplier: doc.name,
					type: "Contact",
				},
			};
		});

		frm.set_query("supplier_primary_address", function (doc) {
			return {
				query: "erpnext.buying.doctype.supplier.supplier.get_supplier_primary",
				filters: {
					supplier: doc.name,
					type: "Address",
				},
			};
		});

		frm.set_query("user", "portal_users", function (doc) {
			return {
				filters: {
					ignore_user_type: true,
				},
			};
		});

		frm.make_methods = {
			"Purchase Order": () =>
				frappe.model.with_doctype("Purchase Order", function () {
					const po = frappe.model.get_new_doc("Purchase Order");
					po.supplier = frm.doc.name;
					frappe.set_route("Form", "Purchase Order", po.name);
				}),
			"Purchase Invoice": () =>
				frappe.model.with_doctype("Purchase Invoice", function () {
					const pi = frappe.model.get_new_doc("Purchase Invoice");
					pi.supplier = frm.doc.name;
					frappe.set_route("Form", "Purchase Invoice", pi.name);
				}),
			"Request for Quotation": () =>
				frappe.model.with_doctype("Request for Quotation", function () {
					const rfq = frappe.model.get_new_doc("Request for Quotation");
					const row = frappe.model.add_child(rfq, "suppliers");
					row.supplier = frm.doc.name;
					frappe.set_route("Form", "Request for Quotation", rfq.name);
				}),
			"Supplier Quotation": () =>
				frappe.model.with_doctype("Supplier Quotation", function () {
					const sq = frappe.model.get_new_doc("Supplier Quotation");
					sq.supplier = frm.doc.name;
					frappe.set_route("Form", "Supplier Quotation", sq.name);
				}),
			"Bank Account": () => erpnext.utils.make_bank_account(frm.doc.doctype, frm.doc.name),
			"Pricing Rule": () => frm.trigger("make_pricing_rule"),
		};
	},

	supplier_group(frm) {
		if (frm.doc.supplier_group) {
			frm.trigger("get_supplier_group_details");
		}
	},

	refresh: function (frm) {
		erpnext.utils.load_party_account_currencies(frm);

		if (frappe.defaults.get_default("supp_master_name") != "Naming Series") {
			frm.toggle_display("naming_series", false);
		} else {
			erpnext.toggle_naming_series(frm);
		}

		if (frm.doc.__islocal) {
			hide_field(["address_html", "contact_html"]);
			frappe.contacts.clear_address_and_contact(frm);
		} else {
			unhide_field(["address_html", "contact_html"]);
			frappe.contacts.render_address_and_contact(frm);

			// custom buttons
			frm.add_custom_button(
				__("Accounting Ledger"),
				function () {
					frappe.set_route("query-report", "General Ledger", {
						party_type: "Supplier",
						party: frm.doc.name,
						party_name: frm.doc.supplier_name,
					});
				},
				__("View")
			);

			frm.add_custom_button(
				__("Accounts Payable"),
				function () {
					frappe.set_route("query-report", "Accounts Payable", {
						party_type: "Supplier",
						party: frm.doc.name,
					});
				},
				__("View")
			);

			for (const doctype in frm.make_methods) {
				frm.add_custom_button(__(doctype), frm.make_methods[doctype], __("Create"));
			}

			if (frm.doc.supplier_group) {
				frm.add_custom_button(
					__("Get Supplier Group Details"),
					function () {
						frm.trigger("get_supplier_group_details");
					},
					__("Actions")
				);
			}

			if (
				cint(frappe.defaults.get_default("enable_common_party_accounting")) &&
				frappe.model.can_create("Party Link")
			) {
				frm.add_custom_button(
					__("Link with Customer"),
					function () {
						frm.trigger("show_party_link_dialog");
					},
					__("Actions")
				);
			}

			// indicators
			erpnext.utils.set_party_dashboard_indicators(frm);

			frm.trigger("render_items_tab");
		}
	},

	render_items_tab(frm) {
		frm.party_items ??= new erpnext.PartyItems(frm, {
			party_type: "Supplier",
			order_doctype: "Purchase Order",
			labels: {
				frequent_description: __("The items ordered most often from this supplier."),
				frequent_empty: __("No purchase orders from this supplier yet."),
				orders_title: __("Submitted purchase orders that include this item"),
				section_title: __("Supplier Specific Items"),
				add_title: __("Add Supplier Specific Item"),
				allowed_description: __("When buying from this supplier, only these items can be selected."),
				allowed_empty: __("No limits set. Every item can be bought from this supplier."),
				first_rule_note: __(
					"After this, only items in Supplier Specific Items can be bought from this supplier."
				),
				item_hint: __("Items bought most often from this supplier are listed first."),
			},
		});
		frm.party_items.refresh();
	},

	on_tab_change(frm) {
		frm.party_items?.show();
	},

	get_supplier_group_details: function (frm) {
		frappe.call({
			type: "QUERY",
			method: "get_supplier_group_details",
			doc: frm.doc,
			callback: function () {
				frm.refresh();
			},
		});
	},

	supplier_primary_address: function (frm) {
		if (frm.doc.supplier_primary_address) {
			frappe.call({
				type: "GET",
				method: "frappe.contacts.doctype.address.address.get_address_display",
				args: {
					address_dict: frm.doc.supplier_primary_address,
				},
				callback: function (r) {
					frm.set_value("primary_address", frappe.utils.html2text(r.message));
				},
			});
		}
		if (!frm.doc.supplier_primary_address) {
			frm.set_value("primary_address", "");
		}
	},

	supplier_primary_contact: function (frm) {
		if (!frm.doc.supplier_primary_contact) {
			frm.set_value("mobile_no", "");
			frm.set_value("email_id", "");
		}
	},

	is_internal_supplier: function (frm) {
		if (frm.doc.is_internal_supplier == 1) {
			frm.toggle_reqd("represents_company", true);
		} else {
			frm.toggle_reqd("represents_company", false);
			frm.set_value("represents_company", "");
			frm.set_value("companies", []);
		}
	},
	show_party_link_dialog: function (frm) {
		const dialog = new frappe.ui.Dialog({
			title: __("Select a Customer"),
			fields: [
				{
					fieldtype: "Link",
					label: __("Customer"),
					options: "Customer",
					fieldname: "customer",
					reqd: 1,
				},
			],
			primary_action: function ({ customer }) {
				frappe.call({
					method: "erpnext.accounts.doctype.party_link.party_link.create_party_link",
					args: {
						primary_role: "Supplier",
						primary_party: frm.doc.name,
						secondary_party: customer,
					},
					freeze: true,
					callback: function () {
						dialog.hide();
						frappe.msgprint({
							message: __("Successfully linked to Customer"),
							alert: true,
						});
					},
					error: function () {
						dialog.hide();
						frappe.msgprint({
							message: __("Linking to Customer Failed. Please try again."),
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
			applicable_for: "Supplier",
			supplier: frm.doc.name,
			buying: 1,
		});
	},
});

frappe.ui.form.on("Party Account", {
	account(frm) {
		if (frm.doctype === "Supplier") {
			erpnext.utils.load_party_account_currencies(frm);
		}
	},
});
