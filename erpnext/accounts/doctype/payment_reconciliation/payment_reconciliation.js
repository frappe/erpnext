// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// For license information, please see license.txt

frappe.provide("erpnext.accounts");
erpnext.accounts.PaymentReconciliationController = class PaymentReconciliationController extends (
	frappe.ui.form.Controller
) {
	onload() {
		this.frm.set_query("party_type", () => {
			return {
				filters: {
					name: ["in", Object.keys(frappe.boot.party_account_types)],
				},
			};
		});

		this.frm.set_query("receivable_payable_account", () => {
			const filters = {
				company: this.frm.doc.company,
				is_group: 0,
				account_type: frappe.boot.party_account_types[this.frm.doc.party_type],
				root_type: this.frm.doc.party_type == "Customer" ? "Asset" : "Liability",
			};
			if (this.frm.doc.party_type === "Employee") {
				filters.account_type = ["in", ["Receivable", "Payable"]];
				filters.root_type = ["in", ["Asset", "Liability"]];
			}
			return { filters };
		});

		this.frm.set_query("default_advance_account", () => {
			return {
				filters: {
					company: this.frm.doc.company,
					is_group: 0,
					account_type: this.frm.doc.party_type == "Customer" ? "Receivable" : "Payable",
					root_type: this.frm.doc.party_type == "Customer" ? "Liability" : "Asset",
				},
			};
		});

		this.frm.set_query("bank_cash_account", () => {
			return {
				filters: [
					["Account", "company", "=", this.frm.doc.company],
					["Account", "is_group", "=", 0],
					["Account", "account_type", "in", ["Bank", "Cash"]],
				],
			};
		});

		this.frm.set_query("cost_center", () => {
			return {
				filters: {
					company: this.frm.doc.company,
					is_group: 0,
				},
			};
		});
		this.frm.set_query("cost_center", "payments", () => {
			return {
				filters: {
					company: this.frm.doc.company,
					is_group: 0,
				},
			};
		});
		this.frm.set_query("cost_center", "allocation", () => {
			return {
				filters: {
					company: this.frm.doc.company,
					is_group: 0,
				},
			};
		});
	}

	refresh() {
		this.frm.disable_save();
		this.set_default_company();
		this.set_party_from_route();
		this.set_party_labels();

		this.frm.set_df_property("invoices", "cannot_delete_rows", true);
		this.frm.set_df_property("payments", "cannot_delete_rows", true);
		this.frm.set_df_property("allocation", "cannot_delete_rows", true);

		this.frm.set_df_property("invoices", "cannot_add_rows", true);
		this.frm.set_df_property("payments", "cannot_add_rows", true);
		this.frm.set_df_property("allocation", "cannot_add_rows", true);

		this.frm.toggle_display("accounting_dimensions_section", false);
		this.show_applied_filters();
		if (this.frm.doc.receivable_payable_account) {
			this.frm.add_custom_button(__("Filter Unreconciled Entries"), () => this.show_filters_dialog());
		}
		if (this.frm.doc.invoices.length && this.frm.doc.payments.length) {
			this.frm.add_custom_button(__("Allocate"), () => this.frm.trigger("allocate"));
			this.frm.change_custom_button_type(__("Allocate"), null, "primary");
		}
		if (this.frm.doc.allocation.length) {
			this.frm.add_custom_button(__("Reconcile"), () => this.frm.trigger("reconcile"));
			this.frm.change_custom_button_type(__("Reconcile"), null, "primary");
			this.frm.change_custom_button_type(__("Allocate"), null, "default");
		}

		this.frm.trigger("set_query_for_dimension_filters");
		this.update_totals();
		this.bind_totals_on_row_select();

		// check for any running reconciliation jobs
		if (this.frm.doc.receivable_payable_account) {
			frappe.call({
				method: "erpnext.accounts.doctype.payment_reconciliation.payment_reconciliation.is_auto_process_enabled",
				type: "GET",
				callback: (r) => {
					if (r.message) {
						this.frm
							.call({
								method: "erpnext.accounts.doctype.process_payment_reconciliation.process_payment_reconciliation.is_any_doc_running",
								args: {
									for_filter: {
										company: this.frm.doc.company,
										party_type: this.frm.doc.party_type,
										party: this.frm.doc.party,
										receivable_payable_account: this.frm.doc.receivable_payable_account,
									},
								},
							})
							.then((r) => {
								if (r.message) {
									let doc_link = frappe.utils.get_form_link(
										"Process Payment Reconciliation",
										r.message,
										true
									);
									let msg = __(
										"Payment Reconciliation Job: {0} is running for this party. Can't reconcile now.",
										[doc_link]
									);
									this.frm.dashboard.add_comment(msg, "yellow");
								}
							});
					}
				},
			});
		}
	}
	set_party_from_route() {
		const { company, party_type, party, payment_name } = frappe.route_options || {};
		if (!party) return;
		frappe.route_options = null;
		this.frm.doc.payment_name = payment_name || "";
		const same_party = party === this.frm.doc.party && party_type === this.frm.doc.party_type;
		this.frm.set_value({ company, party_type, party }).then(() => same_party && this.refetch());
	}

	set_default_company() {
		const default_company = frappe.defaults.get_user_default("Company");
		if (!this.frm.doc.company && default_company) this.frm.set_value("company", default_company);
	}

	set_party_labels() {
		const { party_type } = this.frm.doc;
		this.frm.set_df_property("party", "label", party_type ? __(party_type) : __("Party"));
		const account_type = party_type !== "Employee" && frappe.boot.party_account_types[party_type];
		const label = { Receivable: __("Receivable Account"), Payable: __("Payable Account") }[account_type];
		this.frm.set_df_property(
			"receivable_payable_account",
			"label",
			label || __("Receivable / Payable Account")
		);
	}

	refetch() {
		if (this.frm.doc.receivable_payable_account) this.frm.trigger("get_unreconciled_entries");
	}

	show_filters_dialog() {
		const fields = this.get_filter_fields();
		const fieldnames = fields.filter((df) => df.fieldname).map((df) => df.fieldname);
		this.filters_dialog ??= new frappe.ui.Dialog({
			title: __("Filter Unreconciled Entries"),
			size: "large",
			fields,
			primary_action_label: __("Fetch"),
			primary_action: () => {
				const values = fieldnames.map((f) => [f, this.filters_dialog.get_value(f) || ""]);
				this.filters_dialog.hide();
				const { invoice_name, payment_name, ...others } = Object.fromEntries(values);
				Object.assign(this.frm.doc, { invoice_name, payment_name });
				this.frm.set_value(others).then(() => this.refetch());
			},
		});
		this.filters_dialog.set_values(Object.fromEntries(fieldnames.map((f) => [f, this.frm.doc[f]])));
		this.filters_dialog.show();
	}

	get_filter_groups() {
		const dimensions = this.get_dimension_fields().filter(
			(df) => !frappe.model.no_value_type.includes(df.fieldtype)
		);
		return [
			{
				label: __("Invoices"),
				filters: {
					invoice_name: __("Invoice Number"),
					from_invoice_date: __("From Date"),
					to_invoice_date: __("To Date"),
					minimum_invoice_amount: __("Minimum Amount"),
					maximum_invoice_amount: __("Maximum Amount"),
					invoice_limit: __("Limit"),
				},
			},
			{
				label: __("Payments"),
				filters: {
					payment_name: __("Payment Number"),
					from_payment_date: __("From Date"),
					to_payment_date: __("To Date"),
					minimum_payment_amount: __("Minimum Amount"),
					maximum_payment_amount: __("Maximum Amount"),
					payment_limit: __("Limit"),
					bank_cash_account: __("Bank / Cash Account"),
				},
			},
			{
				label: __("Accounting Dimensions"),
				filters: Object.fromEntries(
					dimensions.map((df) => [df.fieldname, __(df.label, null, df.parent)])
				),
			},
		];
	}

	get_filter_fields() {
		const filter = (fieldname, label) => {
			const { df } = this.frm.fields_dict[fieldname];
			return {
				fieldname,
				label,
				fieldtype: df.fieldtype,
				options: df.options,
				get_query: () => this.frm.fields_dict[fieldname].get_query?.(),
			};
		};
		const [invoices, payments, dimensions] = this.get_filter_groups();
		return [
			...[invoices, payments].flatMap((group) => [
				{ fieldtype: "Column Break", label: group.label },
				...Object.entries(group.filters).map(([fieldname, label]) => filter(fieldname, label)),
			]),
			{ fieldtype: "Section Break", label: dimensions.label, collapsible: 1 },
			...this.get_dimension_fields().map((df) =>
				df.fieldtype === "Column Break"
					? { fieldtype: "Column Break" }
					: filter(df.fieldname, dimensions.filters[df.fieldname])
			),
		];
	}

	show_applied_filters() {
		const dimensions = this.get_filter_groups()[2].filters;
		this.show_table_filters(
			"invoices",
			["from_invoice_date", "to_invoice_date"],
			["minimum_invoice_amount", "maximum_invoice_amount"],
			{ invoice_limit: __("Limit"), ...dimensions }
		);
		this.show_table_filters(
			"payments",
			["from_payment_date", "to_payment_date"],
			["minimum_payment_amount", "maximum_payment_amount"],
			{ payment_limit: __("Limit"), bank_cash_account: __("Bank / Cash Account"), ...dimensions }
		);
	}

	show_table_filters(table, date_fields, amount_fields, other_fields) {
		const range = (label, fieldnames) => {
			const [from, to] = fieldnames.map((f) =>
				this.is_filter_applied(f) ? this.format_filter_value(f) : ""
			);
			if (from && to) return __("{0} {1} to {2}", [label, from, to]);
			if (from) return __("{0} from {1}", [label, from]);
			if (to) return __("{0} up to {1}", [label, to]);
		};
		const applied = [
			range(__("Date"), date_fields),
			range(__("Amount"), amount_fields),
			...Object.entries(other_fields)
				.filter(([fieldname]) => this.is_filter_applied(fieldname))
				.map(([fieldname, label]) => `${label} ${this.format_filter_value(fieldname)}`),
		].filter(Boolean);
		const limit = cint(this.frm.doc[table === "invoices" ? "invoice_limit" : "payment_limit"]);
		const notes = [];
		if (this.entries_fetched && applied.length) {
			notes.push(__("Filtered by {0}", [applied.join(", ")]));
		}
		if (limit && this.frm.doc[table].length >= limit) {
			notes.push(
				__("Showing {0}, which is the limit. Use Filter Unreconciled Entries to find others.", [
					limit,
				])
			);
		}
		const summary = notes.join(" · ");
		this.frm.fields_dict[table].grid.wrapper
			?.find(".grid-description")
			.text(summary)
			.toggle(Boolean(summary));
	}

	is_filter_applied(fieldname) {
		const { df } = this.frm.fields_dict[fieldname];
		const value = this.frm.doc[fieldname];
		if (df.fieldtype === "Int") return cint(value) && cint(value) !== cint(df.default);
		return Boolean(value);
	}

	format_filter_value(fieldname) {
		const { df } = this.frm.fields_dict[fieldname];
		return strip_html(
			frappe.format(this.frm.doc[fieldname], df, { only_value: true, inline: true }, this.frm.doc)
		);
	}

	get_dimension_fields() {
		const fields = this.frm.meta.fields;
		const start = fields.findIndex((df) => df.fieldname === "accounting_dimensions_section");
		const end = fields.findIndex((df, i) => i > start && df.fieldtype === "Section Break");
		return fields.slice(start + 1, end);
	}
	set_query_for_dimension_filters() {
		frappe.call({
			method: "erpnext.accounts.doctype.payment_reconciliation.payment_reconciliation.get_queries_for_dimension_filters",
			type: "GET",
			args: {
				company: this.frm.doc.company,
			},
			callback: (r) => {
				if (!r.exc && r.message) {
					r.message.forEach((x) => {
						this.frm.set_query(x.fieldname, () => {
							return {
								filters: x.filters,
							};
						});
					});
				}
			},
		});
	}

	company() {
		this.frm.set_value("party", "");
		this.frm.set_value("receivable_payable_account", "");
	}

	party_type() {
		this.frm.set_value("party", "");
		this.set_party_labels();
	}

	party() {
		this.frm.set_value("default_advance_account", "");
		this.frm.set_value("receivable_payable_account", "");
		this.frm.trigger("clear_child_tables");

		if (this.frm.doc.party_type && this.frm.doc.party) {
			return frappe
				.call({
					method: "erpnext.accounts.party.get_party_account",
					type: "GET",
					args: {
						company: this.frm.doc.company,
						party_type: this.frm.doc.party_type,
						party: this.frm.doc.party,
						include_advance: 1,
					},
				})
				.then((r) => {
					if (!r.message) return;
					const [account, advance_account] = Array.isArray(r.message) ? r.message : [r.message];
					return this.frm.set_value({
						default_advance_account: advance_account || "",
						receivable_payable_account: account,
					});
				});
		}
	}

	receivable_payable_account() {
		this.frm.trigger("clear_child_tables");
		this.frm.refresh();
		this.refetch();
	}

	invoice_name() {
		this.refetch();
	}

	payment_name() {
		this.refetch();
	}

	clear_child_tables() {
		this.frm.clear_table("invoices");
		this.frm.clear_table("payments");
		this.frm.clear_table("allocation");
		this.frm.refresh_fields();
		this.update_totals();
		this.entries_fetched = false;
	}

	update_totals() {
		const sum_outstanding = (rows) => rows.reduce((total, row) => total + flt(row.outstanding_amount), 0);
		const sum_amount = (rows) => rows.reduce((total, row) => total + flt(row.amount), 0);

		const selected_invoices = this.frm.fields_dict.invoices.grid.get_selected_children();
		const selected_payments = this.frm.fields_dict.payments.grid.get_selected_children();

		const total_invoice_amount = sum_outstanding(selected_invoices);
		const total_payment_amount = sum_amount(selected_payments);
		this.frm.set_value({
			total_invoice_amount,
			total_payment_amount,
			difference_amount: total_invoice_amount - total_payment_amount,
		});
	}

	bind_totals_on_row_select() {
		["invoices", "payments"].forEach((fieldname) => {
			this.frm.fields_dict[fieldname].grid.wrapper
				.off("click.pr_totals")
				.on("click.pr_totals", ".grid-row-check", () => this.update_totals());
		});
	}

	get_unreconciled_entries() {
		this.frm.clear_table("allocation");
		return this.frm.call({
			doc: this.frm.doc,
			method: "get_unreconciled_entries",
			freeze: true,
			freeze_message: __("Fetching invoices and payments..."),
			callback: () => {
				this.entries_fetched = true;
				this.update_totals();
				this.frm.refresh();
			},
		});
	}

	allocate() {
		let payments = this.frm.fields_dict.payments.grid.get_selected_children();
		if (!payments.length) {
			payments = this.frm.doc.payments;
		}
		let invoices = this.frm.fields_dict.invoices.grid.get_selected_children();
		if (!invoices.length) {
			invoices = this.frm.doc.invoices;
		}
		return this.frm.call({
			doc: this.frm.doc,
			method: "allocate_entries",
			args: {
				payments: payments,
				invoices: invoices,
			},
			callback: () => {
				this.frm.refresh();
			},
		});
	}

	reconcile() {
		var show_dialog = this.frm.doc.allocation.filter((d) => d.difference_amount);

		if (show_dialog && show_dialog.length) {
			this.data = [];
			const dialog = new frappe.ui.Dialog({
				title: __("Select Difference Account"),
				size: "extra-large",
				fields: [
					{
						fieldname: "allocation",
						fieldtype: "Table",
						label: __("Allocation"),
						data: this.data,
						in_place_edit: true,
						cannot_add_rows: true,
						get_data: () => {
							return this.data;
						},
						fields: [
							{
								fieldtype: "Data",
								fieldname: "docname",
								in_list_view: 1,
								hidden: 1,
							},
							{
								fieldtype: "Data",
								fieldname: "reference_name",
								label: __("Voucher No"),
								in_list_view: 1,
								read_only: 1,
							},
							{
								fieldtype: "Date",
								fieldname: "gain_loss_posting_date",
								label: __("Posting Date"),
								in_list_view: 1,
								reqd: 1,
							},
							{
								fieldtype: "Link",
								options: "Account",
								in_list_view: 1,
								label: __("Difference Account"),
								fieldname: "difference_account",
								reqd: 1,
								get_query: () => {
									return {
										filters: {
											company: this.frm.doc.company,
											is_group: 0,
										},
									};
								},
							},
							{
								fieldtype: "Currency",
								in_list_view: 1,
								label: __("Difference Amount"),
								fieldname: "difference_amount",
								read_only: 1,
							},
						],
					},
					{
						fieldtype: "HTML",
						options: __(
							"New Journal Entry will be posted for the difference amount. The Posting Date can be modified."
						).bold(),
					},
				],
				primary_action: (values) => {
					const args = values.allocation;

					args.forEach((d) => {
						frappe.model.set_value(
							"Payment Reconciliation Allocation",
							d.docname,
							"difference_account",
							d.difference_account
						);
						frappe.model.set_value(
							"Payment Reconciliation Allocation",
							d.docname,
							"gain_loss_posting_date",
							d.gain_loss_posting_date
						);
					});

					this.reconcile_payment_entries();
					dialog.hide();
				},
				primary_action_label: __("Reconcile Entries"),
			});

			this.frm.doc.allocation.forEach((d) => {
				if (d.difference_amount) {
					dialog.fields_dict.allocation.df.data.push({
						docname: d.name,
						reference_name: d.reference_name,
						difference_amount: d.difference_amount,
						difference_account: d.difference_account,
						gain_loss_posting_date: d.gain_loss_posting_date,
					});
				}
			});

			this.data = dialog.fields_dict.allocation.df.data;
			dialog.fields_dict.allocation.grid.refresh();
			dialog.show();
		} else {
			this.reconcile_payment_entries();
		}
	}

	reconcile_payment_entries() {
		return this.frm.call({
			doc: this.frm.doc,
			method: "reconcile",
			callback: () => {
				this.frm.clear_table("allocation");
				this.frm.refresh();
			},
		});
	}
};

frappe.ui.form.on("Payment Reconciliation Allocation", {
	allocated_amount: function (frm, cdt, cdn) {
		let row = locals[cdt][cdn];
		// filter invoice
		let invoice = frm.doc.invoices.filter((x) => x.invoice_number == row.invoice_number);
		// filter payment
		let payment = frm.doc.payments.filter((x) => x.reference_name == row.reference_name);

		let amount = payment[0].amount;
		for (const d of frm.doc.allocation) {
			if (row.reference_name == d.reference_name && amount) {
				if (d.allocated_amount <= amount) {
					d.amount = amount;
					amount -= d.allocated_amount;
				}
			}
		}

		frm.call({
			doc: frm.doc,
			method: "calculate_difference_on_allocation_change",
			args: {
				payment_entry: payment,
				invoice: invoice,
				allocated_amount: row.allocated_amount,
			},
			callback: (r) => {
				if (r.message) {
					row.difference_amount = r.message;
					frm.refresh();
				}
			},
		});
	},
});

frappe.ui.form.set_controller("Payment Reconciliation", erpnext.accounts.PaymentReconciliationController);
