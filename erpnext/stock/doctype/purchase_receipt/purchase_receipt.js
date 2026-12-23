// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.provide("erpnext.stock");

erpnext.accounts.taxes.setup_tax_filters("Purchase Taxes and Charges");
erpnext.accounts.taxes.setup_tax_validations("Purchase Receipt");
erpnext.buying.setup_buying_controller();

frappe.ui.form.on("Purchase Receipt", {
	setup: (frm) => {
		frm.cscript.tax_table = "Purchase Taxes and Charges";

		frm.custom_make_buttons = {
			"Stock Entry": "Return",
			"Purchase Invoice": "Purchase Invoice",
			"Landed Cost Voucher": "Landed Cost Voucher",
		};

		frm.set_indicator_formatter("item_code", function (doc) {
			return doc.closed ? "gray" : "green";
		});

		frm.set_query("wip_composite_asset", "items", function () {
			return {
				filters: { asset_type: "Composite Asset", docstatus: 0 },
			};
		});

		frm.set_query("taxes_and_charges", function () {
			return {
				filters: { company: frm.doc.company },
			};
		});

		frm.set_query("select_print_heading", function () {
			return {
				filters: [["Print Heading", "docstatus", "!=", "2"]],
			};
		});

		frm.set_query("bom", "items", function (doc, cdt, cdn) {
			let d = locals[cdt][cdn];
			return {
				filters: [
					["BOM", "item", "=", d.item_code],
					["BOM", "is_active", "=", "1"],
					["BOM", "docstatus", "=", "1"],
				],
			};
		});
	},
	onload: function (frm) {
		erpnext.queries.setup_queries(frm, "Warehouse", function () {
			return erpnext.queries.warehouse(frm.doc);
		});

		// An Asset links only submitted receipts. When this receipt was created from an Asset's
		// Purchase Receipt field, hold back the return to the Asset until it is submitted,
		// instead of returning on the first save of the draft.
		if (frm.is_new()) {
			delete frm.asset_from_link;
			const from_link = frappe._from_link;
			if (
				from_link?.field_obj?.frm?.doctype === "Asset" &&
				from_link.field_obj.df?.fieldname === "purchase_receipt"
			) {
				frm.asset_from_link = from_link;
				delete frappe._from_link;
			}
		}
	},

	on_submit: function (frm) {
		const from_link = frm.asset_from_link;
		delete frm.asset_from_link;
		if (from_link && from_link.doc?.docstatus === 0 && !from_link.doc.purchase_receipt) {
			frappe._from_link = from_link;
			frappe.ui.form.update_calling_link(frm.doc);
		}
	},

	refresh: function (frm) {
		if (frm.doc.company) {
			frm.trigger("toggle_display_account_head");
		}

		if (frm.doc.docstatus === 1 && frm.doc.is_return === 1 && frm.doc.per_billed !== 100) {
			frm.add_custom_button(
				__("Debit Note"),
				function () {
					frappe.model.open_mapped_doc({
						method: "erpnext.stock.doctype.purchase_receipt.mapper.make_purchase_invoice",
						frm: frm,
					});
				},
				__("Create")
			);
			frm.page.set_inner_btn_group_as_primary(__("Create"));
		}

		if (frm.doc.docstatus === 1 && frm.doc.is_internal_supplier && !frm.doc.inter_company_reference) {
			frm.add_custom_button(
				__("Delivery Note"),
				function () {
					frappe.model.open_mapped_doc({
						method: "erpnext.stock.doctype.purchase_receipt.mapper.make_inter_company_delivery_note",
						frm: frm,
					});
				},
				__("Create")
			);
		}

		if (frm.doc.docstatus === 0) {
			if (!frm.doc.is_return) {
				frappe.db.get_single_value("Buying Settings", "maintain_same_rate").then((value) => {
					if (value) {
						frm.doc.items.forEach((item) => {
							frm.fields_dict.items.grid.update_docfield_property(
								"rate",
								"read_only",
								item.purchase_order && item.purchase_order_item
							);
						});
					}
				});
			}
		}

		if (frm.doc.docstatus === 1) {
			frm.add_custom_button(
				__("Landed Cost Voucher"),
				() => {
					frm.events.make_lcv(frm);
				},
				__("Create")
			);
		}

		frm.events.add_custom_buttons(frm);
	},

	make_lcv(frm) {
		frappe.call({
			method: "erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_lcv",
			type: "GET",
			args: {
				doctype: frm.doc.doctype,
				docname: frm.doc.name,
			},
			callback: (r) => {
				if (r.message) {
					var doc = frappe.model.sync(r.message);
					frappe.set_route("Form", doc[0].doctype, doc[0].name);
				}
			},
		});
	},

	add_custom_buttons: function (frm) {
		if (frm.doc.docstatus == 0) {
			frm.add_custom_button(
				__("Purchase Invoice"),
				function () {
					if (!frm.doc.supplier) {
						frappe.throw({
							title: __("Mandatory"),
							message: __("Please Select a Supplier"),
						});
					}
					erpnext.utils.map_current_doc({
						method: "erpnext.accounts.doctype.purchase_invoice.mapper.make_purchase_receipt",
						source_doctype: "Purchase Invoice",
						target: frm,
						setters: {
							supplier: frm.doc.supplier,
						},
						get_query_filters: {
							docstatus: 1,
							per_received: ["<", 100],
							company: frm.doc.company,
							update_stock: 0,
						},
						allow_child_item_selection: true,
						child_fieldname: "items",
						child_columns: ["item_code", "item_name", "qty", "received_qty"],
					});
				},
				__("Get Items From")
			);
		}
	},

	company: function (frm) {
		frm.trigger("toggle_display_account_head");
		erpnext.accounts.dimensions.update_dimension(frm, frm.doctype);
	},

	toggle_display_account_head: function (frm) {
		var enabled = erpnext.is_perpetual_inventory_enabled(frm.doc.company);
		frm.fields_dict["items"].grid.set_column_disp(["cost_center"], enabled);
	},
});

erpnext.stock.PurchaseReceiptController = class PurchaseReceiptController extends (
	erpnext.buying.BuyingController
) {
	setup(doc) {
		this.setup_accounting_dimension_triggers();
		this.setup_posting_date_time_check();
		super.setup(doc);

		this.frm.set_query("expense_account", "items", () => {
			return {
				query: "erpnext.controllers.queries.get_expense_account",
				filters: {
					company: this.frm.doc.company,
					disabled: 0,
				},
			};
		});
	}

	refresh() {
		var me = this;
		super.refresh();

		erpnext.accounts.ledger_preview.show_accounting_ledger_preview(this.frm);
		erpnext.accounts.ledger_preview.show_stock_ledger_preview(this.frm);

		if (this.frm.doc.docstatus > 0) {
			this.show_stock_ledger();
			//removed for temporary
			this.show_general_ledger();

			this.frm.add_custom_button(
				__("Asset"),
				function () {
					frappe.route_options = {
						purchase_receipt: me.frm.doc.name,
					};
					frappe.set_route("List", "Asset");
				},
				__("View")
			);

			this.frm.add_custom_button(
				__("Asset Movement"),
				function () {
					frappe.route_options = {
						reference_name: me.frm.doc.name,
					};
					frappe.set_route("List", "Asset Movement");
				},
				__("View")
			);
		}

		if (!this.frm.doc.is_return && this.frm.doc.status != "Closed") {
			if (this.frm.doc.docstatus == 0) {
				this.frm.add_custom_button(
					__("Purchase Order"),
					function () {
						if (!me.frm.doc.supplier) {
							frappe.throw({
								title: __("Mandatory"),
								message: __("Please Select a Supplier"),
							});
						}
						erpnext.utils.map_current_doc({
							method: "erpnext.buying.doctype.purchase_order.mapper.make_purchase_receipt",
							source_doctype: "Purchase Order",
							target: me.frm,
							setters: {
								supplier: me.frm.doc.supplier,
								schedule_date: undefined,
							},
							get_query_filters: {
								docstatus: 1,
								status: ["not in", ["Closed", "On Hold"]],
								per_received: ["<", 99.99],
								company: me.frm.doc.company,
							},
							allow_child_item_selection: true,
							child_fieldname: "items",
							child_columns: ["item_code", "item_name", "qty", "received_qty"],
						});
					},
					__("Get Items From")
				);

				this.frm.add_custom_button(
					__("Delivery Note"),
					function () {
						if (me.frm.doc.supplier && !me.frm.doc.is_internal_supplier) {
							frappe.throw({
								title: __("Invalid Action"),
								message: __("Delivery Notes can only be fetched for internal suppliers."),
							});
						}

						erpnext.utils.map_current_doc({
							method: "erpnext.stock.doctype.delivery_note.mapper.make_inter_company_purchase_receipt",
							source_doctype: "Delivery Note",
							target: me.frm,
							setters: [
								{
									fieldtype: "Link",
									label: __("Supplier"),
									options: "Supplier",
									fieldname: "supplier",
									default: me.frm.doc.supplier,
									get_query: () => {
										return {
											filters: {
												is_internal_supplier: 1,
											},
										};
									},
								},
							],
							get_query_filters: {
								docstatus: 1,
								is_return: 0,
								is_internal_customer: 1,
								status: ["not in", ["Closed", "Stopped"]],
								represents_company: me.frm.doc.company,
								supplier: me.frm.doc.supplier || undefined,
								delivery_note: me.frm.doc.inter_company_reference || undefined,
							},
							get_query_method: "erpnext.controllers.queries.get_delivery_notes_to_be_received",
							columns: ["name", "customer", "posting_date"],
						});
					},
					__("Get Items From")
				);
			}

			if (this.frm.doc.docstatus == 1 && this.frm.doc.status != "Closed") {
				if (this.frm.has_perm("submit")) {
					this.frm.add_custom_button(
						__("Close"),
						() => this.close_purchase_receipt(),
						__("Status")
					);
				}

				this.frm.add_custom_button(
					__("Purchase Return"),
					() => this.make_purchase_return(),
					__("Create")
				);

				this.frm.add_custom_button(
					__("Make Stock Entry"),
					() => this.make_stock_entry(),
					__("Create")
				);

				if (flt(this.frm.doc.per_billed) < 100) {
					this.frm.add_custom_button(
						__("Purchase Invoice"),
						() => this.make_purchase_invoice(),
						__("Create")
					);
				}
				this.frm.add_custom_button(
					__("Sample Retention Stock Entry"),
					() => this.make_retention_stock_entry(),
					__("Create")
				);

				this.frm.page.set_inner_btn_group_as_primary(__("Create"));
			}
		}

		if (
			this.frm.doc.docstatus == 1 &&
			this.frm.doc.status === "Closed" &&
			this.frm.has_perm("submit") &&
			!this.frm.doc.items.every((item) => item.closed)
		) {
			this.frm.add_custom_button(__("Reopen"), () => this.reopen_purchase_receipt(), __("Status"));
		}

		this.set_item_close_buttons();
	}

	set_item_close_buttons() {
		erpnext.item_close.add_buttons(this.frm, erpnext.item_close.billing_config(__("Purchase Invoice")));
	}

	make_purchase_invoice() {
		frappe.model.open_mapped_doc({
			method: "erpnext.stock.doctype.purchase_receipt.mapper.make_purchase_invoice",
			frm: this.frm,
		});
	}

	make_stock_entry() {
		frappe.model.open_mapped_doc({
			method: "erpnext.stock.doctype.purchase_receipt.mapper.make_stock_entry",
			frm: this.frm,
		});
	}

	make_purchase_return() {
		let me = this;

		let has_rejected_items = this.frm.doc.items.filter((item) => {
			if (item.rejected_qty > 0) {
				return true;
			}
		});

		if (has_rejected_items && has_rejected_items.length > 0) {
			frappe.prompt(
				[
					{
						label: __("Return Qty from Rejected Warehouse"),
						fieldtype: "Check",
						fieldname: "return_for_rejected_warehouse",
						default: 1,
					},
				],
				function (values) {
					if (values.return_for_rejected_warehouse) {
						frappe.call({
							method: "erpnext.stock.doctype.purchase_receipt.mapper.make_purchase_return_against_rejected_warehouse",
							type: "GET",
							args: {
								source_name: me.frm.doc.name,
							},
							callback: function (r) {
								if (r.message) {
									frappe.model.sync(r.message);
									frappe.set_route("Form", r.message.doctype, r.message.name);
								}
							},
						});
					} else {
						me.open_purchase_return();
					}
				},
				__("Return Qty"),
				__("Make Return Entry")
			);
		} else {
			this.open_purchase_return();
		}
	}

	open_purchase_return() {
		frappe.model.open_mapped_doc({
			method: "erpnext.stock.doctype.purchase_receipt.mapper.make_purchase_return",
			frm: this.frm,
		});
	}

	close_purchase_receipt() {
		this.update_status("Closed");
	}

	reopen_purchase_receipt() {
		this.update_status("Submitted");
	}

	update_status(status) {
		frappe.ui.form.is_saving = true;
		frappe.call({
			method: "erpnext.stock.doctype.purchase_receipt.purchase_receipt.update_purchase_receipt_status",
			args: { docname: this.frm.doc.name, status: status },
			callback: (r) => {
				if (!r.exc) this.frm.reload_doc();
			},
			always: function () {
				frappe.ui.form.is_saving = false;
			},
		});
	}

	make_retention_stock_entry() {
		frappe.call({
			method: "erpnext.stock.doctype.stock_entry.services.manufacturing.move_sample_to_retention_warehouse",
			args: {
				company: this.frm.doc.company,
				items: this.frm.doc.items,
			},
			callback: function (r) {
				if (r.message) {
					var doc = frappe.model.sync(r.message)[0];
					frappe.set_route("Form", doc.doctype, doc.name);
				} else {
					frappe.msgprint(
						__("Purchase Receipt does not have any Item for which Retain Sample is enabled.")
					);
				}
			},
		});
	}

	apply_putaway_rule() {
		if (this.frm.doc.apply_putaway_rule) erpnext.apply_putaway_rule(this.frm);
	}

	items_add(doc, cdt, cdn) {
		const row = frappe.get_doc(cdt, cdn);
		const field_copy = ["expense_account", "cost_center"];
		if (doc.project) {
			frappe.model.set_value(cdt, cdn, "project", doc.project);
		} else {
			field_copy.push("project");
		}
		this.frm.script_manager.copy_from_first_row("items", row, field_copy);
	}
};

frappe.ui.form.set_controller("Purchase Receipt", erpnext.stock.PurchaseReceiptController);

frappe.provide("erpnext.buying");

frappe.ui.form.on("Purchase Receipt Item", {
	item_code: function (frm, cdt, cdn) {
		var d = locals[cdt][cdn];
		frappe.db.get_value("Item", { name: d.item_code }, "sample_quantity", (r) => {
			frappe.model.set_value(cdt, cdn, "sample_quantity", r.sample_quantity);
			validate_sample_quantity(frm, cdt, cdn);
		});
	},
	qty: function (frm, cdt, cdn) {
		validate_sample_quantity(frm, cdt, cdn);
	},
	sample_quantity: function (frm, cdt, cdn) {
		validate_sample_quantity(frm, cdt, cdn);
	},
	batch_no: function (frm, cdt, cdn) {
		validate_sample_quantity(frm, cdt, cdn);
	},
});

var validate_sample_quantity = function (frm, cdt, cdn) {
	var d = locals[cdt][cdn];
	if (d.sample_quantity && d.qty) {
		frappe.call({
			method: "erpnext.stock.doctype.stock_entry.services.manufacturing.validate_sample_quantity",
			type: "GET",
			args: {
				batch_no: d.batch_no,
				item_code: d.item_code,
				sample_quantity: d.sample_quantity,
				qty: d.qty,
				company: frm.doc.company,
			},
			callback: (r) => {
				frappe.model.set_value(cdt, cdn, "sample_quantity", r.message);
			},
		});
	}
};
