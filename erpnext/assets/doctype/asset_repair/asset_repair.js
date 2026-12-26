// Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Asset Repair", {
	setup: function (frm) {
		frm.ignore_doctypes_on_cancel_all = ["Serial and Batch Bundle", "Stock Entry"];

		frm.fields_dict.cost_center.get_query = function (doc) {
			return {
				filters: {
					is_group: 0,
					company: doc.company,
				},
			};
		};

		frm.fields_dict.project.get_query = function (doc) {
			return {
				filters: {
					company: doc.company,
				},
			};
		};

		frm.set_query("asset", function () {
			return {
				filters: {
					company: frm.doc.company,
					docstatus: 1,
				},
			};
		});

		frm.set_query("purchase_invoice", "invoices", function () {
			return {
				query: "erpnext.assets.doctype.asset_repair.asset_repair.get_purchase_invoice",
				filters: {
					company: frm.doc.company,
				},
			};
		});

		frm.set_query("expense_account", "invoices", function (doc, cdt, cdn) {
			let row = locals[cdt][cdn];
			return {
				query: "erpnext.assets.doctype.asset_repair.asset_repair.get_expense_accounts",
				filters: {
					purchase_invoice: row.purchase_invoice,
				},
			};
		});

		frm.set_query("warehouse", "stock_items", function () {
			return {
				filters: {
					is_group: 0,
					company: frm.doc.company,
				},
			};
		});

		frm.set_query("serial_and_batch_bundle", "stock_items", (doc, cdt, cdn) => {
			let row = locals[cdt][cdn];
			return {
				filters: {
					item_code: row.item_code,
					voucher_type: doc.doctype,
					voucher_no: ["in", [doc.name, ""]],
					is_cancelled: 0,
				},
			};
		});
	},

	refresh: function (frm) {
		frm.events.show_general_ledger(frm);

		let sbb_field = frm.get_docfield("stock_items", "serial_and_batch_bundle");
		if (sbb_field) {
			sbb_field.get_route_options_for_new_doc = (row) => {
				return {
					item_code: row.doc.item_code,
					voucher_type: frm.doc.doctype,
				};
			};
		}
		if (frm.doc.asset) {
			frappe.db.get_value("Asset", frm.doc.asset, "status").then(({ message }) => {
				frm.set_df_property(
					"capitalize_repair_cost",
					"read_only",
					message && message.status === "Fully Depreciated"
				);
			});
		}
	},

	show_general_ledger: function (frm) {
		if (frm.doc.docstatus > 0) {
			frm.add_custom_button(
				__("Accounting Ledger"),
				function () {
					frappe.route_options = {
						voucher_no: frm.doc.name,
						from_date: frm.doc.completion_date,
						to_date: moment(frm.doc.modified).format("YYYY-MM-DD"),
						company: frm.doc.company,
						categorize_by: "",
						show_cancelled_entries: frm.doc.docstatus === 2,
					};
					frappe.set_route("query-report", "General Ledger");
				},
				__("View")
			);
		}
	},

	repair_status: (frm) => {
		if (frm.doc.repair_status == "Completed" && !frm.doc.completion_date) {
			frm.set_value("completion_date", frappe.datetime.system_datetime());
		}

		frm.events.set_downtime(frm);
	},

	failure_date: (frm) => {
		frm.events.set_downtime(frm);
	},

	completion_date: (frm) => {
		frm.events.set_downtime(frm);
		frm.events.refresh_consumed_item_rates(frm);
	},

	set_downtime: (frm) => {
		if (frm.doc.repair_status != "Completed" || !frm.doc.failure_date || !frm.doc.completion_date) {
			frm.set_value("downtime", null);
			return;
		}

		frappe.call({
			method: "erpnext.assets.doctype.asset_repair.asset_repair.get_downtime",
			type: "GET",
			args: {
				failure_date: frm.doc.failure_date,
				completion_date: frm.doc.completion_date,
			},
			callback: function (r) {
				if (r.message) {
					frm.set_value("downtime", r.message + " Hrs");
				}
			},
		});
	},

	stock_items_on_form_rendered() {
		erpnext.setup_serial_or_batch_no();
	},

	stock_consumption: function (frm) {
		if (!frm.doc.stock_consumption) {
			frm.clear_table("stock_items");
			frm.refresh_field("stock_items");
		}
	},

	refresh_consumed_item_rates: function (frm) {
		(frm.doc.stock_items || []).forEach((row) => {
			if (row.item_code && row.warehouse) {
				frm.events.set_consumed_item_rate(frm, row.doctype, row.name);
			}
		});
	},

	get_stock_posting_datetime: function (frm) {
		// submit issues the stock at completion_date, so pick and price it at that moment
		let posting_datetime = frm.doc.completion_date || frappe.datetime.system_datetime();
		return posting_datetime.split(" ");
	},

	set_consumed_item_rate: function (frm, cdt, cdn) {
		let item = locals[cdt][cdn];
		let [posting_date, posting_time] = frm.events.get_stock_posting_datetime(frm);

		frappe.call({
			method: "erpnext.stock.utils.get_incoming_rate",
			type: "GET",
			args: {
				args: {
					item_code: item.item_code,
					warehouse: item.warehouse,
					posting_date: posting_date,
					posting_time: posting_time,
					qty: -1 * flt(item.consumed_quantity),
					serial_no: item.serial_no,
					serial_and_batch_bundle: item.serial_and_batch_bundle,
					company: frm.doc.company,
				},
			},
			callback: function (r) {
				frappe.model.set_value(cdt, cdn, "valuation_rate", r.message);
			},
		});
	},
});

frappe.ui.form.on("Asset Repair Purchase Invoice", {
	purchase_invoice: function (frm, cdt, cdn) {
		frappe.model.set_value(cdt, cdn, {
			expense_account: "",
			repair_cost: 0,
		});
	},

	expense_account: function (frm, cdt, cdn) {
		let row = locals[cdt][cdn];

		if (!row.purchase_invoice || !row.expense_account) {
			frappe.model.set_value(cdt, cdn, "repair_cost", 0);
			return;
		}

		frappe.call({
			method: "erpnext.assets.doctype.asset_repair.asset_repair.get_unallocated_repair_cost",
			type: "GET",
			args: {
				purchase_invoice: row.purchase_invoice,
				expense_account: row.expense_account,
			},
			callback: function (r) {
				if (r.message !== undefined) {
					if (r.message > 0) {
						frappe.model.set_value(cdt, cdn, "repair_cost", r.message);
					} else {
						frappe.model.set_value(cdt, cdn, "repair_cost", 0);
						let pi_link = frappe.utils.get_form_link(
							"Purchase Invoice",
							row.purchase_invoice,
							true
						);
						frappe.msgprint({
							message: __(
								"Row {0}: The entire expense amount for account {1} in {2} has already been allocated.",
								[row.idx, row.expense_account.bold(), pi_link]
							),
							indicator: "orange",
						});
					}
				}
			},
		});
	},
});

frappe.ui.form.on("Asset Repair Consumed Item", {
	item_code: function (frm, cdt, cdn) {
		let row = locals[cdt][cdn];
		frappe.model.set_value(cdt, cdn, { serial_and_batch_bundle: "", serial_no: "" }).then(() => {
			if (row.item_code && row.warehouse) {
				frm.events.set_consumed_item_rate(frm, cdt, cdn);
			}
		});
	},

	warehouse: function (frm, cdt, cdn) {
		var item = locals[cdt][cdn];

		if (!item.item_code) {
			frappe.msgprint(__("Please select an item code before setting the warehouse."));
			frappe.model.set_value(cdt, cdn, "warehouse", "");
			return;
		}

		frappe.model.set_value(cdt, cdn, { serial_and_batch_bundle: "", serial_no: "" }).then(() => {
			frm.events.set_consumed_item_rate(frm, cdt, cdn);
		});
	},

	consumed_quantity: function (frm, cdt, cdn) {
		var row = locals[cdt][cdn];
		frappe.model.set_value(cdt, cdn, "total_value", flt(row.consumed_quantity) * flt(row.valuation_rate));

		if (row.warehouse && !row.serial_and_batch_bundle) {
			frm.events.set_consumed_item_rate(frm, cdt, cdn);
		}
	},

	valuation_rate: function (frm, cdt, cdn) {
		var row = locals[cdt][cdn];
		frappe.model.set_value(cdt, cdn, "total_value", flt(row.consumed_quantity) * flt(row.valuation_rate));
	},

	pick_serial_and_batch(frm, cdt, cdn) {
		let item = locals[cdt][cdn];
		let doc = frm.doc;

		frappe.db.get_value("Item", item.item_code, ["has_batch_no", "has_serial_no"]).then((r) => {
			if (r.message && (r.message.has_batch_no || r.message.has_serial_no)) {
				item.has_serial_no = r.message.has_serial_no;
				item.has_batch_no = r.message.has_batch_no;
				item.qty = item.consumed_quantity;
				item.type_of_transaction = item.consumed_quantity > 0 ? "Outward" : "Inward";

				item.title = item.has_serial_no ? __("Select Serial No") : __("Select Batch No");

				if (item.has_serial_no && item.has_batch_no) {
					item.title = __("Select Serial and Batch");
				}
				[frm.doc.posting_date, frm.doc.posting_time] = frm.events.get_stock_posting_datetime(frm);

				new erpnext.SerialBatchPackageSelector(frm, item, (r) => {
					if (r) {
						frappe.model.set_value(item.doctype, item.name, {
							serial_and_batch_bundle: r.name,
							use_serial_batch_fields: 0,
							valuation_rate: r.avg_rate,
							consumed_quantity: Math.abs(r.total_qty),
						});
					}
				});
			}
		});
	},
});
