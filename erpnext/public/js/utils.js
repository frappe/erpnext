// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt
frappe.provide("erpnext");
frappe.provide("erpnext.utils");
frappe.provide("erpnext.stock.utils");

$.extend(erpnext, {
	get_currency: function (company) {
		if (company)
			return frappe.get_doc(":Company", company)?.default_currency || frappe.boot.sysdefaults.currency;
		else return frappe.boot.sysdefaults.currency;
	},

	get_presentation_currency_list: () => {
		const docs = frappe.boot.docs;
		let currency_list = docs.filter((d) => d.doctype === ":Currency").map((d) => d.name);
		currency_list.unshift("");
		return currency_list;
	},

	toggle_serial_batch_fields(frm) {
		let hide_fields = cint(frappe.user_defaults?.enable_serial_and_batch_no_for_item) === 0 ? 1 : 0;
		if (!hide_fields) {
			return;
		}

		let fields = ["serial_and_batch_bundle", "use_serial_batch_fields", "serial_no", "batch_no"];

		if (
			[
				"Stock Entry",
				"Purchase Receipt",
				"Purchase Invoice",
				"Stock Reconciliation",
				"Subcontracting Receipt",
			].includes(frm.doc.doctype)
		) {
			fields.push("add_serial_batch_bundle");
		}

		if (["Stock Reconciliation"].includes(frm.doc.doctype)) {
			fields.push("reconcile_all_serial_batch");
		}

		if (["Sales Invoice", "Delivery Note", "Pick List"].includes(frm.doc.doctype)) {
			fields.push("pick_serial_and_batch");
		}

		if (["Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"].includes(frm.doc.doctype)) {
			fields.push(
				"add_serial_batch_for_rejected_qty",
				"rejected_serial_and_batch_bundle",
				"rejected_serial_no"
			);
		}

		let child_name = "items";
		if (frm.doc.doctype === "Pick List") {
			child_name = "locations";
		}

		if (frm.doc.doctype === "Asset Capitalization") {
			child_name = "stock_items";
		}

		let sn_field = frm.fields_dict[child_name].grid.docfields.filter((d) => d.fieldname === "serial_no");
		if (sn_field?.length && sn_field[0].hidden === 1) {
			// Already field is hidden
			return;
		}

		fields.forEach((field) => {
			if (frm.fields_dict[child_name].get_field(field)) {
				frm.fields_dict[child_name].grid.update_docfield_property(field, "hidden", hide_fields);

				frm.fields_dict[child_name].grid.update_docfield_property(
					field,
					"in_list_view",
					hide_fields ? 0 : 1
				);

				if (
					frm.doc.doctype === "Subcontracting Receipt" &&
					![
						"add_serial_batch_for_rejected_qty",
						"rejected_serial_and_batch_bundle",
						"rejected_serial_no",
					].includes(field)
				) {
					frm.fields_dict["supplied_items"].grid.update_docfield_property(
						field,
						"hidden",
						hide_fields
					);

					frm.fields_dict["supplied_items"].grid.update_docfield_property(
						field,
						"in_list_view",
						hide_fields ? 0 : 1
					);
				}
			}
		});

		if (frm.doc.doctype === "Subcontracting Receipt") {
			frm.fields_dict["supplied_items"].grid.reset_grid();
		}

		frm.fields_dict[child_name].grid.reset_grid();
	},

	// nosemgrep: frappe-semgrep-rules.rules.frappe-cur-frm-usage
	toggle_naming_series: function (frm = cur_frm) {
		if (frm?.fields_dict.naming_series && frm.meta.naming_rule == 'By "Naming Series" field') {
			frm.toggle_display("naming_series", frm.doc.__islocal ? true : false);
		}
	},

	hide_company: function (frm) {
		if (frm?.fields_dict.company) {
			var companies = Object.keys(locals[":Company"] || {});
			if (companies.length === 1) {
				if (!frm.doc.company) frm.set_value("company", companies[0]);
				frm.toggle_display("company", false);
			} else if (erpnext.last_selected_company) {
				if (!frm.doc.company) frm.set_value("company", erpnext.last_selected_company);
			}
		}
	},

	is_perpetual_inventory_enabled: function (company) {
		if (company) {
			let company_local = locals[":Company"] && locals[":Company"][company];
			if (company_local) {
				return cint(company_local.enable_perpetual_inventory);
			}
		}
	},

	stale_rate_allowed: () => {
		return cint(frappe.boot.sysdefaults.allow_stale);
	},

	setup_serial_or_batch_no: function () {
		// Deprecated in v15
	},

	route_to_adjustment_jv: (args) => {
		frappe.model.with_doctype("Journal Entry", () => {
			// route to adjustment Journal Entry to handle Account Balance and Stock Value mismatch
			let journal_entry = frappe.model.get_new_doc("Journal Entry");

			args.accounts.forEach((je_account) => {
				let child_row = frappe.model.add_child(journal_entry, "accounts");
				child_row.account = je_account.account;
				child_row.debit_in_account_currency = je_account.debit_in_account_currency;
				child_row.credit_in_account_currency = je_account.credit_in_account_currency;
				child_row.party_type = "";
			});
			frappe.set_route("Form", "Journal Entry", journal_entry.name);
		});
	},

	route_to_pending_reposts: (args) => {
		frappe.set_route("List", "Repost Item Valuation", args);
	},
});

$.extend(erpnext.utils, {
	async load_serial_batch_titles(item_code, rows) {
		await Promise.all(
			[
				["Serial No", "serial_no"],
				["Batch", "batch_no"],
			].map(async ([doctype, field]) => {
				const names = [...new Set(rows.map((row) => row[field]))].filter(
					(name) => name && !frappe.utils.get_link_title(doctype, name)
				);
				if (!names.length) return;
				const numbers = await frappe.xcall(
					"erpnext.stock.doctype.serial_and_batch_bundle.api.get_serial_batch_numbers",
					{ item_code, doctype, names },
					"GET"
				);
				for (const [name, number] of Object.entries(numbers)) {
					frappe.utils.add_link_title(doctype, name, number);
				}
			})
		);
	},

	format_serial_batch_number(value, row, column, data, default_formatter) {
		const reference = column.serial_batch;
		if (!reference) {
			return default_formatter(value, row, column, data);
		}
		const name = data?.[reference.fieldname];
		const label = frappe.utils.escape_html(value || "");
		if (
			!name ||
			(reference.multiple && /[\n,]/.test(name)) ||
			!frappe.model.can_read(reference.doctype)
		) {
			return label;
		}
		return frappe.utils.get_form_link(
			reference.doctype,
			reference.multiple ? name.trim() : name,
			true,
			label
		);
	},

	set_party_dashboard_indicators: function (frm) {
		if (frm.doc.__onload && frm.doc.__onload.dashboard_info) {
			var company_wise_info = frm.doc.__onload.dashboard_info;
			if (company_wise_info.length > 1) {
				company_wise_info.forEach(function (info) {
					erpnext.utils.add_indicator_for_multicompany(frm, info);
				});
			} else if (company_wise_info.length === 1) {
				frm.dashboard.add_indicator(
					__("Annual Billing: {0}", [
						format_currency(
							company_wise_info[0].billing_this_year,
							company_wise_info[0].currency
						),
					]),
					"blue"
				);
				var info = company_wise_info[0];
				var is_advance = info.balance_label !== "Total Unpaid";
				var indicator_label =
					info.balance_label === "Total Advance Paid"
						? __("Total Advance Paid: {0}", [format_currency(info.balance_amount, info.currency)])
						: info.balance_label === "Total Advance Received"
						? __("Total Advance Received: {0}", [
								format_currency(info.balance_amount, info.currency),
						  ])
						: __("Total Unpaid: {0}", [format_currency(info.balance_amount, info.currency)]);
				frm.dashboard.add_indicator(
					indicator_label,
					is_advance ? "green" : info.balance_amount ? "orange" : "green"
				);

				if (company_wise_info[0].loyalty_points) {
					frm.dashboard.add_indicator(
						__("Loyalty Points: {0}", [company_wise_info[0].loyalty_points]),
						"blue"
					);
				}
			}
		}
	},

	view_serial_batch_nos: function (frm) {
		// the Serial and Batch Summary report only lists submitted bundles
		if (!frm.doc?.items || frm.doc.docstatus !== 1) {
			return;
		}

		let bundle_ids = frm.doc.items.filter((d) => d.serial_and_batch_bundle);

		if (bundle_ids?.length) {
			frm.add_custom_button(
				__("Serial / Batch Nos"),
				() => {
					frappe.route_options = {
						voucher_no: frm.doc.name,
						voucher_type: frm.doc.doctype,
						from_date: frm.doc.posting_date || frm.doc.transaction_date,
						to_date: frm.doc.posting_date || frm.doc.transaction_date,
						company: frm.doc.company,
					};
					frappe.set_route("query-report", "Serial and Batch Summary");
				},
				__("View")
			);
		}
	},

	add_indicator_for_multicompany: function (frm, info) {
		frm.dashboard.stats_area.show();
		frm.dashboard.stats_area_row.addClass("flex");
		frm.dashboard.stats_area_row.css("flex-wrap", "wrap");

		var is_advance = info.balance_label !== "Total Unpaid";
		var color = is_advance ? "green" : info.balance_amount ? "orange" : "green";
		var balance_label_text =
			info.balance_label === "Total Advance Paid"
				? __("Total Advance Paid")
				: info.balance_label === "Total Advance Received"
				? __("Total Advance Received")
				: __("Total Unpaid");

		var indicator = $(
			'<div class="flex-column col-xs-6">' +
				'<div style="margin-top:10px"><h6>' +
				info.company +
				"</h6></div>" +
				'<div class="badge-link small" style="margin-bottom:10px"><span class="indicator blue">' +
				"Annual Billing: " +
				format_currency(info.billing_this_year, info.currency) +
				"</span></div>" +
				'<div class="badge-link small" style="margin-bottom:10px">' +
				'<span class="indicator ' +
				color +
				'">' +
				balance_label_text +
				": " +
				format_currency(info.balance_amount, info.currency) +
				"</span></div>" +
				"</div>"
		).appendTo(frm.dashboard.stats_area_row);

		if (info.loyalty_points) {
			$(
				'<div class="badge-link small" style="margin-bottom:10px"><span class="indicator blue">' +
					"Loyalty Points: " +
					info.loyalty_points +
					"</span></div>"
			).appendTo(indicator);
		}

		return indicator;
	},

	get_party_name: function (party_type) {
		var dict = {
			Customer: "customer_name",
			Supplier: "supplier_name",
			Employee: "employee_name",
			Member: "member_name",
		};
		return dict[party_type];
	},

	copy_value_in_all_rows: function (doc, dt, dn, table_fieldname, fieldname) {
		var d = locals[dt][dn];
		if (d[fieldname]) {
			var cl = doc[table_fieldname] || [];
			for (var i = 0; i < cl.length; i++) {
				if (!cl[i][fieldname]) cl[i][fieldname] = d[fieldname];
			}
		}
		refresh_field(table_fieldname);
	},

	get_terms: function (tc_name, doc, callback) {
		if (tc_name) {
			return frappe.call({
				method: "erpnext.setup.doctype.terms_and_conditions.terms_and_conditions.get_terms_and_conditions",
				type: "QUERY",
				args: {
					template_name: tc_name,
					doc: doc,
				},
				callback: function (r) {
					callback(r);
				},
			});
		}
	},

	make_bank_account: function (doctype, docname) {
		frappe.new_doc("Bank Account", {
			party_type: doctype,
			party: docname,
		});
	},

	add_blank_option_to_dimension_filter: function (filter) {
		if (filter.has_blank_option) {
			return;
		}

		const blank_option = {
			// Document names cannot contain ">", so this cannot collide with a dimension value.
			value: "__blank__>",
			label: __("Not Set"),
			description: __("Not Set"),
		};
		const get_data =
			filter.get_data?.bind(filter) ||
			((txt) => {
				const query = filter.get_query?.call(filter) || {};
				return frappe.db.get_link_options(filter.options, txt, query.filters);
			});
		const on_make = filter.on_make;

		filter.fieldtype = "MultiSelectList";
		filter.on_make = function (control) {
			on_make?.call(this, control);
			control._options = [
				blank_option,
				...(control._options || []).filter((option) => option.value !== blank_option.value),
			];
		};
		filter.get_data = (txt) =>
			Promise.resolve(get_data(txt)).then((options) => [blank_option, ...(options || [])]);
		filter.has_blank_option = true;
	},

	add_dimensions: function (report_name, index) {
		let filters = frappe.query_reports[report_name].filters;
		filters
			.filter((filter) => ["cost_center", "project"].includes(filter.fieldname))
			.forEach((filter) => erpnext.utils.add_blank_option_to_dimension_filter(filter));

		frappe.call({
			method: "erpnext.accounts.doctype.accounting_dimension.accounting_dimension.get_dimensions_for_user",
			type: "GET",
			callback: function (r) {
				let accounting_dimensions = r.message[0];
				accounting_dimensions.forEach((dimension) => {
					let filter = filters.find((el) => el.fieldname === dimension["fieldname"]);
					let fieldname = dimension["fieldname"];

					if (filter && filter.fieldtype !== "MultiSelectList") {
						fieldname = frappe.query_reports[report_name].dimension_filter_aliases?.[fieldname];
						if (!fieldname) return;
						filter = null;
					}

					if (!filter) {
						filter = {
							fieldname,
							label: __(dimension["label"]),
							fieldtype: "MultiSelectList",
							get_data: function (txt) {
								return erpnext.utils.get_link_options(dimension["document_type"], txt);
							},
						};
						filters.splice(index, 0, filter);
					}

					// Existing scalar filters may have report-specific handling.
					if (filter.fieldtype === "MultiSelectList") {
						erpnext.utils.add_blank_option_to_dimension_filter(filter);
					}
				});
			},
		});
	},

	add_inventory_dimensions: function (report_name, index) {
		let filters = frappe.query_reports[report_name].filters;

		frappe.call({
			method: "erpnext.stock.doctype.inventory_dimension.inventory_dimension.get_inventory_dimensions",
			type: "GET",
			callback: function (r) {
				if (r.message && r.message.length) {
					r.message.forEach((dimension) => {
						let existing_filter = filters.filter((el) => el.fieldname === dimension["fieldname"]);

						if (!existing_filter.length) {
							filters.splice(index, 0, {
								fieldname: dimension["fieldname"],
								label: __(dimension["doctype"]),
								fieldtype: "MultiSelectList",
								depends_on: ["Stock Balance", "Serial and Batch Wise Stock Balance"].includes(
									report_name
								)
									? "eval:doc.show_dimension_wise_stock === 1"
									: "",
								get_data: function (txt) {
									return erpnext.utils.get_link_options(dimension["doctype"], txt);
								},
							});
						} else {
							existing_filter[0]["fieldtype"] = "MultiSelectList";
							existing_filter[0]["get_data"] = function (txt) {
								return erpnext.utils.get_link_options(dimension["doctype"], txt);
							};
						}
					});
				}
			},
		});
	},

	make_subscription: function (doctype, docname) {
		frappe.call({
			method: "frappe.automation.doctype.auto_repeat.auto_repeat.make_auto_repeat",
			args: {
				doctype: doctype,
				docname: docname,
			},
			callback: function (r) {
				var doclist = frappe.model.sync(r.message);
				frappe.set_route("Form", doclist[0].doctype, doclist[0].name);
			},
		});
	},

	/**
	 * Checks if the first row of a given child table is empty
	 * @param child_table - Child table Doctype
	 * @return {Boolean}
	 **/
	first_row_is_empty: function (child_table) {
		if ($.isArray(child_table) && child_table.length > 0) {
			return !child_table[0].item_code;
		}
		return false;
	},

	/**
	 * Removes the first row of a child table if it is empty
	 * @param {_Frm} frm - The current form
	 * @param {String} child_table_name - The child table field name
	 * @return {Boolean}
	 **/
	remove_empty_first_row: function (frm, child_table_name) {
		const rows = frm["doc"][child_table_name];
		if (this.first_row_is_empty(rows)) {
			frm["doc"][child_table_name] = rows.splice(1);
		}
		return rows;
	},
	/**
	 * Row flags for the Account / Cost Center trees: the caller's badges plus
	 * a shared "Disabled" marker for records shown through the tree's
	 * "include disabled" toggle.
	 * @param {Object} node tree node (from treeview_settings.onrender)
	 * @param {Array<string|HTMLElement>} flags badge markup / elements
	 */
	render_tree_node_flags: function (node, flags = []) {
		if (cint(node.data?.disabled)) {
			flags.push(frappe.ui.badge({ label: __("Disabled"), variant: "outline" }));
			node.$tree_link.find("a.tree-label").addClass("text-ink-gray-5");
		}
		if (!flags.length) return;
		const $flags = $(
			'<span class="tree-node-flags inline-flex items-center gap-1.5 ms-2 shrink-0"></span>'
		);
		flags.forEach((flag) => $flags.append(flag));
		$flags.insertAfter(node.$tree_link.find("a.tree-label"));
	},

	get_tree_options: function (option) {
		// get valid options for tree based on user permission & locals dict
		let unscrub_option = frappe.model.unscrub(option);
		let user_permission = frappe.defaults.get_user_permissions();
		let options;

		if (user_permission && user_permission[unscrub_option]) {
			options = user_permission[unscrub_option].map((perm) => perm.doc);
		} else {
			options = $.map(locals[`:${unscrub_option}`], function (c) {
				return c.name;
			}).sort();
		}

		// filter unique values, as there may be multiple user permissions for any value
		return options.filter((value, index, self) => self.indexOf(value) === index);
	},
	get_tree_default: function (option) {
		// set default for a field based on user permission
		let options = this.get_tree_options(option);
		if (options.includes(frappe.defaults.get_default(option))) {
			return frappe.defaults.get_default(option);
		} else {
			return options[0];
		}
	},
	overrides_parent_value_in_all_rows: function (doc, dt, dn, table_fieldname, fieldname, parent_fieldname) {
		if (doc[parent_fieldname]) {
			let cl = doc[table_fieldname] || [];
			for (let i = 0; i < cl.length; i++) {
				cl[i][fieldname] = doc[parent_fieldname];
			}
			frappe.refresh_field(table_fieldname);
		}
	},
	create_new_doc: function (doctype, update_fields) {
		frappe.model.with_doctype(doctype, function () {
			var new_doc = frappe.model.get_new_doc(doctype);
			for (let [key, value] of Object.entries(update_fields)) {
				new_doc[key] = value;
			}
			frappe.ui.form.make_quick_entry(doctype, null, null, new_doc);
		});
	},

	// check if payments app is installed on site, if not warn user.
	check_payments_app: () => {
		if (frappe.boot.versions && !frappe.boot.versions.payments) {
			const marketplace_link =
				'<a href="https://frappecloud.com/marketplace/apps/payments">Marketplace</a>';
			const github_link = '<a href="https://github.com/frappe/payments/">GitHub</a>';
			const msg = __("payments app is not installed. Please install it from {0} or {1}", [
				marketplace_link,
				github_link,
			]);
			frappe.msgprint(msg);
		}
	},

	pick_serial_and_batch_bundle(frm, cdt, cdn, type_of_transaction, warehouse_field) {
		let item_row = frappe.get_doc(cdt, cdn);
		item_row.type_of_transaction = type_of_transaction;

		frappe.db.get_value("Item", item_row.item_code, ["has_batch_no", "has_serial_no"]).then((r) => {
			item_row.has_batch_no = r.message.has_batch_no;
			item_row.has_serial_no = r.message.has_serial_no;

			new erpnext.SerialBatchPackageSelector(frm, item_row, (r) => {
				if (r) {
					let update_values = {
						serial_and_batch_bundle: r.name,
						qty: Math.abs(r.total_qty),
					};

					if (!warehouse_field) {
						warehouse_field = "warehouse";
					}

					if (r.warehouse) {
						update_values[warehouse_field] = r.warehouse;
					}

					frappe.model.set_value(item_row.doctype, item_row.name, update_values);
				}
			});
		});
	},

	get_link_options: function (doctype, txt, filters) {
		const page_length = cint(frappe.boot.sysdefaults?.link_field_results_limit) || 10;
		return frappe.db.get_link_options(doctype, txt, filters, page_length);
	},

	get_fiscal_year: function (date, with_dates = false, raise_on_missing = true) {
		if (!frappe.boot.setup_complete) {
			return;
		}
		const today = frappe.datetime.get_today();
		if (!date) {
			date = today;
		}

		let fiscal_year = "";
		if (
			frappe.boot.current_fiscal_year &&
			date >= frappe.boot.current_fiscal_year[1] &&
			date <= frappe.boot.current_fiscal_year[2]
		) {
			if (with_dates) fiscal_year = frappe.boot.current_fiscal_year;
			else fiscal_year = frappe.boot.current_fiscal_year[0];
		} else if (today != date) {
			frappe.call({
				method: "erpnext.accounts.utils.get_fiscal_year",
				type: "GET", // make it cacheable
				args: {
					date: date,
					raise_on_missing: raise_on_missing,
				},
				async: false,
				callback: function (r) {
					if (r.message) {
						if (with_dates) fiscal_year = r.message;
						else fiscal_year = r.message[0];
					}
				},
			});
		}
		return fiscal_year;
	},

	set_letter_head: function (frm) {
		if (frm.fields_dict.letter_head) {
			frappe.db.get_value("Company", frm.doc.company, "default_letter_head").then((res) => {
				if (res.message?.default_letter_head) {
					frm.set_value("letter_head", res.message.default_letter_head);
				}
			});
		}
	},

	// round off flag of each tax withholding category, as last read from the server
	tax_withholding_round_off: {},

	set_withholding_amount: function (cdt, cdn) {
		const category = frappe.get_doc(cdt, cdn).tax_withholding_category;
		const round_off = erpnext.utils.tax_withholding_round_off;

		const set_amount = () => {
			const row = frappe.get_doc(cdt, cdn);
			if (!row || row.docstatus) return;

			const digits = round_off[category] ? 0 : precision("withholding_amount", row);
			const withholding_amount = flt((row.taxable_amount * row.tax_rate) / 100, digits);
			frappe.model.set_value(cdt, cdn, "withholding_amount", withholding_amount);
		};

		// set the amount at once, so that a save right after the edit does not send the old one
		set_amount();
		if (!category) return;

		// a save waits for this call, and the callback runs before the save goes on;
		// frappe.db.get_value would run it in a later promise, after the save resumes
		frappe.call({
			url: "/api/v2/document/Tax%20Withholding%20Category",
			type: "GET",
			api_version: "v2",
			args: { fields: ["round_off_tax_amount"], filters: { name: category }, limit: 1 },
			callback: (r) => {
				const flag = cint(r.data[0]?.round_off_tax_amount);
				if (flag === round_off[category]) return;

				round_off[category] = flag;
				set_amount();
			},
		});
	},
});

erpnext.utils.get_default_account = function (company, purpose) {
	// purpose is a key of erpnext.accounts.default_accounts, for example "RECEIVABLE"
	return locals[":Company"]?.[company]?.default_accounts?.[purpose];
};

erpnext.utils.confirm_negative_stock = function (frm) {
	if (!frm.doc.allow_negative_stock) return;

	frappe.confirm(
		__(
			"Using negative stock disables FIFO/Moving average valuation when inventory is negative. This is considered dangerous from accounting point of view.<br>Do you still want to enable negative inventory?"
		),
		() => {},
		() => frm.set_value("allow_negative_stock", 0)
	);
};

erpnext.utils.select_alternate_items = function (opts) {
	const frm = opts.frm;
	const warehouse_field = opts.warehouse_field || "warehouse";
	const item_field = opts.item_field || "item_code";

	this.data = [];
	const dialog = new frappe.ui.Dialog({
		title: __("Select Alternate Item"),
		fields: [
			{ fieldtype: "Section Break", label: __("Items") },
			{
				fieldname: "alternative_items",
				fieldtype: "Table",
				cannot_add_rows: true,
				in_place_edit: true,
				data: this.data,
				get_data: () => {
					return this.data;
				},
				fields: [
					{
						fieldtype: "Data",
						fieldname: "docname",
						hidden: 1,
					},
					{
						fieldtype: "Link",
						fieldname: "item_code",
						options: "Item",
						in_list_view: 1,
						read_only: 1,
						label: __("Item Code"),
					},
					{
						fieldtype: "Link",
						fieldname: "alternate_item",
						options: "Item",
						default: "",
						in_list_view: 1,
						label: __("Alternate Item"),
						onchange: function () {
							const item_code = this.get_value();
							const warehouse = this.grid_row.on_grid_fields_dict.warehouse.get_value();
							if (item_code && warehouse) {
								frappe.call({
									method: "erpnext.stock.utils.get_latest_stock_qty",
									type: "GET",
									args: {
										item_code: item_code,
										warehouse: warehouse,
									},
									callback: (r) => {
										this.grid_row.on_grid_fields_dict.actual_qty.set_value(
											r.message || 0
										);
									},
								});
							}
						},
						get_query: (e) => {
							return {
								query: "erpnext.stock.doctype.item_alternative.item_alternative.get_alternative_items",
								filters: {
									item_code: e.item_code,
								},
							};
						},
					},
					{
						fieldtype: "Link",
						fieldname: "warehouse",
						options: "Warehouse",
						default: "",
						in_list_view: 1,
						label: __("Warehouse"),
						onchange: function () {
							const warehouse = this.get_value();
							const item_code = this.grid_row.on_grid_fields_dict.item_code.get_value();
							if (item_code && warehouse) {
								frappe.call({
									method: "erpnext.stock.utils.get_latest_stock_qty",
									type: "GET",
									args: {
										item_code: item_code,
										warehouse: warehouse,
									},
									callback: (r) => {
										this.grid_row.on_grid_fields_dict.actual_qty.set_value(
											r.message || 0
										);
									},
								});
							}
						},
					},
					{
						fieldtype: "Float",
						fieldname: "actual_qty",
						default: 0,
						read_only: 1,
						in_list_view: 1,
						label: __("Available Qty"),
					},
				],
			},
		],
		primary_action: function (values) {
			const args = values.alternative_items;
			const alternative_items = args.filter((d) => {
				if (d.alternate_item && d.item_code != d.alternate_item) {
					return true;
				}
			});

			alternative_items.forEach((d) => {
				let row = frappe.get_doc(opts.child_doctype, d.docname);
				let qty = null;
				if (row.doctype === "Work Order Item") {
					qty = row.required_qty;
				} else {
					qty = row.qty;
				}
				row[item_field] = d.alternate_item;
				frappe.model.set_value(row.doctype, row.name, "qty", qty);
				frappe.model.set_value(row.doctype, row.name, opts.original_item_field, d.item_code);
				frm.trigger(item_field, row.doctype, row.name);
			});

			refresh_field(opts.child_docname);
			this.hide();
		},
		primary_action_label: __("Update"),
	});

	frm.doc[opts.child_docname].forEach((d) => {
		if (!opts.condition || opts.condition(d)) {
			dialog.fields_dict.alternative_items.df.data.push({
				docname: d.name,
				item_code: d[item_field],
				warehouse: d[warehouse_field],
				actual_qty: d.actual_qty,
			});
		}
	});

	this.data = dialog.fields_dict.alternative_items.df.data;
	dialog.fields_dict.alternative_items.grid.refresh();
	dialog.show();
};

erpnext.utils.update_child_items = function (opts) {
	const frm = opts.frm;
	const cannot_add_row = typeof opts.cannot_add_row === "undefined" ? true : opts.cannot_add_row;
	const child_docname = typeof opts.cannot_add_row === "undefined" ? "items" : opts.child_docname;
	const child_meta = frappe.get_meta(`${frm.doc.doctype} Item`);
	const has_reserved_stock = opts.has_reserved_stock ? true : false;
	const get_precision = (fieldname) => child_meta.fields.find((f) => f.fieldname == fieldname).precision;
	const get_item_details = (item_code, row) =>
		frm.call({
			method: "erpnext.stock.get_item_details.get_item_details",
			args: {
				doc: frm.doc,
				ctx: {
					item_code: item_code,
					set_warehouse: frm.doc.set_warehouse,
					customer: frm.doc.customer || frm.doc.party_name,
					quotation_to: frm.doc.quotation_to,
					supplier: frm.doc.supplier,
					currency: frm.doc.currency,
					is_internal_supplier: frm.doc.is_internal_supplier,
					is_internal_customer: frm.doc.is_internal_customer,
					conversion_rate: frm.doc.conversion_rate,
					price_list: frm.doc.selling_price_list || frm.doc.buying_price_list,
					price_list_currency: frm.doc.price_list_currency,
					plc_conversion_rate: frm.doc.plc_conversion_rate,
					company: frm.doc.company,
					order_type: frm.doc.order_type,
					is_pos: cint(frm.doc.is_pos),
					is_return: cint(frm.doc.is_return),
					is_subcontracted: frm.doc.is_subcontracted,
					ignore_pricing_rule: frm.doc.ignore_pricing_rule,
					doctype: frm.doc.doctype,
					name: frm.doc.name,
					qty: row.qty || 1,
					uom: row.uom,
					pos_profile: cint(frm.doc.is_pos) ? frm.doc.pos_profile : "",
					tax_category: frm.doc.tax_category,
					child_doctype: frm.doc.doctype + " Item",
				},
			},
		});

	this.data = frm.doc[opts.child_docname]
		.filter((d) => !d.closed)
		.map((d) => {
			return {
				docname: d.name,
				name: d.name,
				item_code: d.item_code,
				item_name: d.item_name,
				delivery_date: d.delivery_date,
				schedule_date: d.schedule_date,
				conversion_factor: d.conversion_factor,
				qty: d.qty,
				rate: d.rate,
				uom: d.uom,
				warehouse: d.warehouse,
				fg_item: d.fg_item,
				fg_item_qty: d.fg_item_qty,
				description: d.description,
			};
		});

	const fields = [
		{
			fieldtype: "Data",
			fieldname: "docname",
			read_only: 1,
			hidden: 1,
		},
		{
			fieldtype: "Link",
			fieldname: "item_code",
			options: "Item",
			in_list_view: 1,
			read_only_depends_on: "eval:doc.docname",
			label: __("Item Code"),
			formatter: (value) => value,
			get_query: function () {
				let filters;
				if (frm.doc.doctype == "Sales Order") {
					if (frm.doc.is_subcontracted) {
						filters = { is_sales_item: 1, is_stock_item: 0 };
					} else {
						filters = { is_sales_item: 1 };
					}
				} else if (frm.doc.doctype == "Purchase Order") {
					if (frm.doc.is_subcontracted) {
						filters = { is_purchase_item: 1, is_stock_item: 0 };
					} else {
						filters = { is_purchase_item: 1 };
					}
				} else if (frm.doc.doctype == "Quotation") {
					filters = { is_sales_item: 1 };
				} else if (frm.doc.doctype == "Supplier Quotation") {
					filters = { is_purchase_item: 1 };
				}
				return {
					query: "erpnext.controllers.queries.item_query",
					filters: filters,
				};
			},
			change: function () {
				const me = this;

				get_item_details(this.value, me.doc).then((r) => {
					if (r.message) {
						const {
							qty,
							price_list_rate,
							uom,
							conversion_factor,
							item_name,
							bom_no,
							description,
							warehouse,
						} = r.message;
						const row = dialog.fields_dict.trans_items.df.data.find(
							(row) => row.name == me.doc.name
						);
						if (row) {
							Object.assign(row, {
								conversion_factor: me.doc.conversion_factor || conversion_factor,
								uom: me.doc.uom || uom,
								qty: me.doc.qty || qty,
								rate: me.doc.rate || price_list_rate,
								price_list_rate: price_list_rate,
								item_name: item_name,
								bom_no: bom_no,
								description: me.doc.description || description,
								warehouse: warehouse,
							});
							dialog.fields_dict.trans_items.grid.refresh();
						}
					}
				});
			},
		},
		{
			fieldtype: "Data",
			fieldname: "item_name",
			label: __("Item Name"),
			read_only: 1,
			in_list_view: 1,
		},
		{
			fieldtype: "Link",
			fieldname: "uom",
			options: "UOM",
			read_only: 0,
			label: __("UOM"),
			reqd: 1,
			get_query: (row) => ({
				query: "erpnext.controllers.queries.get_item_uom_query",
				filters: { item_code: row.item_code },
			}),
			onchange: function () {
				frappe.call({
					method: "erpnext.stock.get_item_details.get_conversion_factor",
					type: "GET",
					args: { item_code: this.doc.item_code, uom: this.value },
					callback: (r) => {
						if (!r.exc) {
							if (this.doc.conversion_factor == r.message.conversion_factor) return;

							const docname = this.doc.docname;
							dialog.fields_dict.trans_items.df.data.some((doc) => {
								if (doc.docname == docname) {
									doc.conversion_factor = r.message.conversion_factor;
									dialog.fields_dict.trans_items.grid.refresh();
									return true;
								}
							});
						}
					},
				});

				if (!this.doc.docname) {
					get_item_details(this.doc.item_code, this.doc).then((r) => {
						this.doc.price_list_rate = r.message.price_list_rate;
					});
				}
			},
		},
		{
			fieldtype: "Float",
			fieldname: "qty",
			default: 0,
			read_only: 0,
			in_list_view: 1,
			label: __("Qty"),
			precision: get_precision("qty"),
		},
		{
			fieldtype: "Currency",
			fieldname: "rate",
			options: "currency",
			default: 0,
			read_only: 0,
			in_list_view: 1,
			label: __("Rate"),
			precision: get_precision("rate"),
		},
		{
			fieldtype: "Text Editor",
			fieldname: "description",
			read_only: 0,
			label: __("Description"),
		},
	];

	if (frm.doc.doctype == "Sales Order" || frm.doc.doctype == "Purchase Order") {
		fields.splice(3, 0, {
			fieldtype: "Date",
			fieldname: frm.doc.doctype == "Sales Order" ? "delivery_date" : "schedule_date",
			in_list_view: 1,
			label: frm.doc.doctype == "Sales Order" ? __("Delivery Date") : __("Reqd by date"),
			default: frm.doc.doctype == "Sales Order" ? frm.doc.delivery_date : frm.doc.schedule_date,
			reqd: 1,
		});
		fields.splice(4, 0, {
			fieldtype: "Float",
			fieldname: "conversion_factor",
			label: __("Conversion Factor"),
			precision: get_precision("conversion_factor"),
		});
	}

	const warehouse_df = child_meta.fields.find((f) => f.fieldname == "warehouse");
	if (warehouse_df) {
		fields.splice(3, 0, {
			fieldtype: "Link",
			fieldname: "warehouse",
			options: "Warehouse",
			in_list_view: 1,
			label: __(warehouse_df.label),
			// only new rows may set it, existing rows would leave their
			// reserved qty stranded in the previous warehouse's bin
			read_only_depends_on: "eval:doc.docname",
			get_query: () => {
				return {
					filters: {
						company: frm.doc.company,
						is_group: 0,
						disabled: 0,
					},
				};
			},
		});
	}

	if (["Purchase Order", "Sales Order"].includes(frm.doc.doctype) && frm.doc.is_subcontracted) {
		fields.push(
			{
				fieldtype: "Link",
				fieldname: "fg_item",
				options: "Item",
				reqd: 1,
				in_list_view: 0,
				read_only: 0,
				disabled: 0,
				label: __("Finished Good Item"),
				get_query: () => {
					return {
						query: "erpnext.controllers.queries.subcontracted_item_query",
					};
				},
			},
			{
				fieldtype: "Float",
				fieldname: "fg_item_qty",
				reqd: 1,
				default: 0,
				read_only: 0,
				in_list_view: 0,
				label: __("Finished Good Item Qty"),
				precision: get_precision("fg_item_qty"),
			}
		);
	}

	let dialog = new frappe.ui.Dialog({
		title: __("Update Items"),
		size: "extra-large",
		fields: [
			{
				fieldname: "trans_items",
				fieldtype: "Table",
				label: "Items",
				cannot_add_rows: cannot_add_row,
				in_place_edit: false,
				reqd: 1,
				data: this.data,
				get_data: () => {
					return this.data;
				},
				fields: fields,
			},
		],
		primary_action: function () {
			if (
				frm.doctype == "Sales Order" &&
				has_reserved_stock &&
				frm.doc.is_subcontracted == 0 &&
				!frm.doc.per_picked
			) {
				this.hide();
				frappe.confirm(
					__(
						"The reserved stock will be released when you update items. Are you certain you wish to proceed?"
					),
					() => this.update_items()
				);
			} else {
				this.update_items();
			}
		},
		update_items: function () {
			const trans_items = this.get_values()["trans_items"].filter((item) => !!item.item_code);
			frappe.call({
				method: "erpnext.controllers.accounts_controller.update_child_qty_rate",
				freeze: true,
				args: {
					parent_doctype: frm.doc.doctype,
					trans_items: trans_items,
					parent_doctype_name: frm.doc.name,
					child_docname: child_docname,
				},
				callback: function () {
					frm.reload_doc();
				},
			});
			this.hide();
			refresh_field("items");
		},
		primary_action_label: __("Update"),
	});

	dialog.show();
};

erpnext.utils.map_current_doc = function (opts) {
	// nosemgrep: frappe-semgrep-rules.rules.frappe-cur-frm-usage
	const frm = opts.target || cur_frm;

	function _map() {
		if ($.isArray(frm.doc.items) && frm.doc.items.length > 0) {
			// remove first item row if empty
			if (!frm.doc.items[0].item_code) {
				frm.doc.items = frm.doc.items.splice(1);
			}

			// find the doctype of the items table
			var items_doctype = frappe.meta.get_docfield(frm.doctype, "items").options;

			// find the link fieldname from items table for the given
			// source_doctype
			var link_fieldname = null;
			frappe.get_meta(items_doctype).fields.forEach(function (d) {
				if (d.options === opts.source_doctype) link_fieldname = d.fieldname;
			});

			// search in existing items if the source_name is already set and full qty fetched
			var already_set = false;
			var item_qty_map = {};

			$.each(frm.doc.items, function (i, d) {
				opts.source_name.forEach(function (src) {
					if (d[link_fieldname] == src) {
						already_set = true;
						if (item_qty_map[d.item_code]) item_qty_map[d.item_code] += flt(d.qty);
						else item_qty_map[d.item_code] = flt(d.qty);
					}
				});
			});

			if (already_set) {
				opts.source_name.forEach(function (src) {
					frappe.model.with_doc(opts.source_doctype, src, function (r) {
						var source_doc = frappe.model.get_doc(opts.source_doctype, src);
						$.each(source_doc.items || [], function (i, row) {
							if (row.qty > flt(item_qty_map[row.item_code])) {
								already_set = false;
								return false;
							}
						});
					});

					if (already_set) {
						frappe.msgprint(
							__("You have already selected items from {0} {1}", [__(opts.source_doctype), src])
						);
						return;
					}
				});
			}
		}

		return frappe.call({
			// Sometimes we hit the limit for URL length of a GET request
			// as we send the full target_doc. Hence this is a POST request.
			type: "POST",
			method: "frappe.model.mapper.map_docs",
			args: {
				method: opts.method,
				source_names: opts.source_name,
				target_doc: frm.doc,
				args: opts.args,
			},
			freeze: true,
			freeze_message: __("Mapping {0} ...", [opts.source_doctype]),
			callback: function (r) {
				if (!r.exc) {
					frappe.model.sync(r.message);
					frm.dirty();
					frm.refresh();
				}
			},
		});
	}

	let query_args = {};
	if (opts.get_query_filters) {
		query_args.filters = opts.get_query_filters;
	}

	if (opts.get_query_method) {
		query_args.query = opts.get_query_method;
	}

	if (query_args.filters || query_args.query) {
		opts.get_query = () => JSON.parse(JSON.stringify(query_args));
	}

	if (opts.source_doctype) {
		let data_fields = [];
		if (["Purchase Receipt", "Delivery Note", "Purchase Invoice"].includes(opts.source_doctype)) {
			let target_meta = frappe.get_meta(frm.doc.doctype);
			if (target_meta.fields.find((f) => f.fieldname === "taxes")) {
				data_fields.push({
					fieldname: "merge_taxes",
					fieldtype: "Check",
					label: __("Merge taxes from multiple documents"),
				});
			}
		}
		const d = new frappe.ui.form.MultiSelectDialog({
			doctype: opts.source_doctype,
			target: opts.target,
			date_field: opts.date_field || undefined,
			setters: opts.setters,
			read_only_setters: opts.read_only_setters,
			data_fields: data_fields,
			get_query: opts.get_query,
			add_filters_group: 1,
			allow_child_item_selection: opts.allow_child_item_selection,
			child_fieldname: opts.child_fieldname,
			child_columns: opts.child_columns,
			columns: opts.columns,
			size: opts.size,
			action: function (selections, args) {
				let values = selections;
				if (values.length === 0) {
					frappe.msgprint(__("Please select {0}", [opts.source_doctype]));
					return;
				}

				opts.source_name = Array.isArray(values) ? [...new Set(values)] : values;

				if (
					opts.allow_child_item_selection ||
					["Purchase Receipt", "Delivery Note", "Pick List"].includes(opts.source_doctype)
				) {
					// args contains filtered child docnames
					opts.args = args;
				}
				d.dialog.hide();
				_map();
			},
		});

		return d;
	}

	if (opts.source_name) {
		opts.source_name = [opts.source_name];
		_map();
	}
};

frappe.form.link_formatters["Item"] = function (value, doc, df) {
	return add_link_title(value, doc, df, "item_name");
};

frappe.form.link_formatters["Employee"] = function (value, doc, df) {
	return add_link_title(value, doc, df, "employee_name");
};

frappe.form.link_formatters["Project"] = function (value, doc, df) {
	return add_link_title(value, doc, df, "project_name");
};

/**
 * Add a title to a link value based on the provided document and field information.
 *
 * @param {string} value - The value to add a link title to.
 * @param {Object} doc - The document object.
 * @param {Object} df - The field object.
 * @param {string} title_field - The field name for the title.
 * @returns {string} - The link value with the added title.
 */
function add_link_title(value, doc, df, title_field) {
	const title_belongs_to_value =
		(df.options !== df.parent || value === doc.name) &&
		!is_title_fetched_from_another_link(value, doc, df, title_field);
	if (value && title_belongs_to_value && doc[title_field]) {
		if (doc[title_field] !== value && doc[df.fieldname] === value) {
			return value + ": " + doc[title_field];
		} else if (doc.doctype == df.parent) {
			return doc[title_field];
		} else {
			return value;
		}
	} else {
		return value;
	}
}

// e.g. employee_name fetched from employee does not describe reports_to
function is_title_fetched_from_another_link(value, doc, df, title_field) {
	const fetch_from = frappe.meta.get_docfield(df.parent || doc.doctype, title_field)?.fetch_from;
	return Boolean(fetch_from) && doc[fetch_from.split(".")[0]] !== value;
}

// add description on posting time
$(document).on("app_ready", function () {
	if (!frappe.datetime.is_timezone_same()) {
		$.each(
			[
				"Stock Reconciliation",
				"Stock Entry",
				"Stock Ledger Entry",
				"Delivery Note",
				"Purchase Receipt",
				"Sales Invoice",
			],
			function (i, d) {
				frappe.ui.form.on(d, "onload", function (frm) {
					frm.set_df_property("posting_time", "description", frappe.sys_defaults.time_zone);
				});
			}
		);
	}
});

// Show SLA dashboard
$(document).on("app_ready", function () {
	$.each(frappe.boot.service_level_agreement_doctypes, function (_i, d) {
		frappe.ui.form.on(d, {
			onload: function (frm) {
				if (!frm.doc.service_level_agreement) return;

				frappe.call({
					method: "erpnext.support.doctype.service_level_agreement.service_level_agreement.get_service_level_agreement_filters",
					type: "GET",
					args: {
						doctype: frm.doc.doctype,
						name: frm.doc.service_level_agreement,
						customer: frm.doc.customer,
					},
					callback: function (r) {
						if (r && r.message) {
							frm.set_query("priority", function () {
								return {
									filters: {
										name: ["in", r.message.priority],
									},
								};
							});
							frm.set_query("service_level_agreement", function () {
								return {
									filters: {
										name: ["in", r.message.service_level_agreements],
									},
								};
							});
						}
					},
				});
			},

			refresh: function (frm) {
				if (
					frm.doc.status !== "Closed" &&
					frm.doc.service_level_agreement &&
					["First Response Due", "Resolution Due"].includes(frm.doc.agreement_status)
				) {
					frappe.db
						.get_doc("Service Level Agreement", frm.doc.service_level_agreement)
						.then((sla) => {
							let statuses = sla.pause_sla_on;
							const hold_statuses = [];
							$.each(statuses, (_i, entry) => {
								hold_statuses.push(entry.status);
							});
							if (hold_statuses.includes(frm.doc.status)) {
								frm.dashboard.clear_headline();
								let message = {
									indicator: "orange",
									msg: __("SLA is on hold since {0}", [
										moment(frm.doc.on_hold_since).fromNow(true),
									]),
								};
								frm.dashboard.set_headline_alert(
									'<div class="row">' +
										'<div class="col-xs-12">' +
										'<span class="indicator whitespace-nowrap ' +
										message.indicator +
										'"><span>' +
										message.msg +
										"</span></span> " +
										"</div>" +
										"</div>"
								);
							} else {
								set_time_to_resolve_and_response(frm, sla.apply_sla_for_resolution);
							}
						});
				} else if (frm.doc.service_level_agreement) {
					frm.dashboard.clear_headline();

					let agreement_status =
						frm.doc.agreement_status == "Fulfilled"
							? { indicator: "green", msg: "Service Level Agreement has been fulfilled" }
							: { indicator: "red", msg: "Service Level Agreement Failed" };

					frm.dashboard.set_headline_alert(
						'<div class="row">' +
							'<div class="col-xs-12">' +
							'<span class="indicator whitespace-nowrap ' +
							agreement_status.indicator +
							'"><span class="hidden-xs">' +
							agreement_status.msg +
							"</span></span> " +
							"</div>" +
							"</div>"
					);
				}
			},
		});
	});
});

function set_time_to_resolve_and_response(frm, apply_sla_for_resolution) {
	frm.dashboard.clear_headline();

	let time_to_respond;
	if (!frm.doc.first_responded_on) {
		time_to_respond = get_time_left(frm.doc.response_by, frm.doc.agreement_status);
	} else {
		time_to_respond = get_status(frm.doc.response_by, frm.doc.first_responded_on);
	}

	let alert = `
		<div class="row">
			<div class="col-xs-12 col-sm-6">
				<span class="indicator whitespace-nowrap ${time_to_respond.indicator}">
					<span>Time to Respond: ${time_to_respond.diff_display}</span>
				</span>
			</div>`;

	if (apply_sla_for_resolution) {
		let time_to_resolve;
		if (!frm.doc.resolution_date) {
			time_to_resolve = get_time_left(frm.doc.sla_resolution_by, frm.doc.agreement_status);
		} else {
			time_to_resolve = get_status(frm.doc.sla_resolution_by, frm.doc.sla_resolution_date);
		}

		alert += `
			<div class="col-xs-12 col-sm-6">
				<span class="indicator whitespace-nowrap ${time_to_resolve.indicator}">
					<span>Time to Resolve: ${time_to_resolve.diff_display}</span>
				</span>
			</div>`;
	}

	alert += "</div>";

	frm.dashboard.set_headline_alert(alert);
}

function get_time_left(timestamp, agreement_status) {
	const diff = moment(timestamp).diff(frappe.datetime.system_datetime(true));
	const diff_display = diff >= 44500 ? moment.duration(diff).humanize() : "Failed";
	let indicator = diff_display == "Failed" && agreement_status != "Fulfilled" ? "red" : "green";
	return { diff_display: diff_display, indicator: indicator };
}

function get_status(expected, actual) {
	const time_left = moment(expected).diff(moment(actual));
	if (time_left >= 0) {
		return { diff_display: "Fulfilled", indicator: "green" };
	} else {
		return { diff_display: "Failed", indicator: "red" };
	}
}

function attach_selector_button(inner_text, append_loction, context, grid_row) {
	let $btn_div = $("<div>").css({ "margin-bottom": "10px", "margin-top": "10px" }).appendTo(append_loction);
	let $btn = $(`<button class="btn btn-sm btn-default">${inner_text}</button>`).appendTo($btn_div);

	$btn.on("click", function () {
		context.show_serial_batch_selector(grid_row.frm, grid_row.doc, "", "", true);
	});
}

$.extend(erpnext.stock.utils, {
	set_item_details_using_barcode(frm, child_row, callback) {
		const barcode_scanner = new erpnext.utils.BarcodeScanner({ frm: frm });
		barcode_scanner.scan_api_call(child_row.barcode, async (r) => {
			if (r.message?.candidates) {
				r.message = await erpnext.utils.BarcodeScanner.select_scan_match(r.message.candidates);
				if (!r.message) return;
			}
			return callback(r);
		});
	},

	get_serial_range(range_string, separator) {
		/* Return an array of serial numbers generated from a range string.

		Examples (using separator "::"):
			- "1::5" => ["1", "2", "3", "4", "5"]
			- "SN0009::12" => ["SN0009", "SN0010", "SN0011", "SN0012"]
			- "ABC//05::8" => ["ABC//05", "ABC//06", "ABC//07", "ABC//08"]
		*/
		if (!range_string) {
			return;
		}

		const [start_str, end_str] = range_string.trim().split(separator);

		if (!start_str || !end_str) {
			return;
		}

		const end_int = parseInt(end_str);
		const length_difference = start_str.length - end_str.length;
		const start_int = parseInt(start_str.substring(length_difference));

		if (isNaN(start_int) || isNaN(end_int) || end_int < start_int) {
			return;
		}

		const max_serial_nos = 100000;
		if (end_int - start_int >= max_serial_nos) {
			frappe.throw(__("A Serial No Range cannot have more than {0} Serial Nos", [max_serial_nos]));
		}

		const serial_numbers = Array(end_int - start_int + 1)
			.fill(1)
			.map((x, y) => x + y)
			.map((x) => x + start_int - 1);
		return serial_numbers.map((val) => {
			return start_str.substring(0, length_difference) + val.toString().padStart(end_str.length, "0");
		});
	},
});

erpnext.utils.add_quality_control_lot_buttons = function (frm) {
	// On a submitted source document, surface the Quality Control Lots it
	// quarantined so the inspection can be created right from here.
	frappe.db
		.get_list("Quality Control Lot", {
			filters: {
				source_document_type: frm.doc.doctype,
				source_document: frm.doc.name,
				status: ["in", ["Under Inspection", "Awaiting Release", "Partially Released"]],
			},
			fields: [
				"name",
				"item_code",
				"batch_no",
				"company",
				"received_qty",
				"decided_qty",
				"accepted_qty",
				"rejected_qty",
				"pending_qty",
				"inspection_template",
				"inspection_basis",
			],
		})
		.then((all_lots) => {
			if (!all_lots || !all_lots.length) {
				return;
			}

			const awaiting = all_lots.filter(
				(lot) => flt(lot.decided_qty) - flt(lot.rejected_qty) - flt(lot.accepted_qty) > 0
			);
			if (awaiting.length) {
				frm.add_custom_button(
					__("Quality Control Release ({0})", [awaiting.length]),
					() => erpnext.utils.release_lots(awaiting),
					__("Create")
				);
			}

			const lots = all_lots.filter((lot) => flt(lot.received_qty) - flt(lot.decided_qty) > 0);
			if (!lots.length) {
				return;
			}

			if (lots.length === 1) {
				const lot = lots[0];
				frm.add_custom_button(
					__("Quality Inspection"),
					() => {
						frappe.new_doc("Quality Inspection", {
							inspection_type: "Incoming",
							reference_type: "Quality Control Lot",
							reference_name: lot.name,
							item_code: lot.item_code,
							batch_no: lot.batch_no,
							inspection_basis: lot.inspection_basis,
							sample_size: lot.inspection_basis === "Each Quantity" ? 0 : lot.pending_qty,
							quality_inspection_template: lot.inspection_template,
						});
					},
					__("Create")
				);
				return;
			}

			frm.add_custom_button(
				__("Quality Inspections ({0})", [lots.length]),
				() => erpnext.utils.pick_lots_to_inspect(lots),
				__("Create")
			);
		});
};

erpnext.utils.lot_selection_columns = function () {
	return [
		{
			fieldname: "name",
			fieldtype: "Data",
			label: __("Quality Control Lot"),
			in_list_view: 1,
			read_only: 1,
			columns: 3,
		},
		{
			fieldname: "item_code",
			fieldtype: "Link",
			options: "Item",
			label: __("Item"),
			in_list_view: 1,
			read_only: 1,
			columns: 3,
		},
		{
			fieldname: "batch_no",
			fieldtype: "Link",
			options: "Batch",
			label: __("Batch"),
			in_list_view: 1,
			read_only: 1,
			columns: 3,
		},
		{
			fieldname: "qty",
			fieldtype: "Float",
			label: __("Quantity"),
			in_list_view: 1,
			read_only: 1,
			columns: 2,
		},
	];
};

erpnext.utils.release_lots = function (lots) {
	const company = lots[0].company;
	const dialog = new frappe.ui.Dialog({
		title: __("Release Quarantined Stock"),
		size: "large",
		fields: [
			{
				fieldtype: "Link",
				fieldname: "release_warehouse",
				label: __("Release Into"),
				options: "Warehouse",
				reqd: 1,
				get_query: () => ({
					filters: [
						["Warehouse", "company", "in", ["", company]],
						["Warehouse", "is_group", "=", 0],
						["Warehouse", "warehouse_type", "!=", "Quality"],
					],
				}),
			},
			{
				fieldtype: "Table",
				fieldname: "lots",
				label: __("Accepted, Awaiting Release"),
				cannot_add_rows: true,
				cannot_delete_rows: true,
				in_place_edit: true,
				data: lots.map((lot) => ({
					name: lot.name,
					item_code: lot.item_code,
					batch_no: lot.batch_no,
					qty: flt(lot.decided_qty) - flt(lot.rejected_qty) - flt(lot.accepted_qty),
				})),
				fields: erpnext.utils.lot_selection_columns(),
			},
		],
		primary_action_label: __("Release"),
		primary_action(values) {
			const chosen = (values.lots || []).filter((row) => row.__checked).map((row) => row.name);
			if (!chosen.length) {
				frappe.msgprint(__("Select at least one Quality Control Lot."));
				return;
			}

			frappe.call({
				method: "erpnext.stock.services.quality_release.make_releases_for_lots",
				args: {
					lots: JSON.stringify(chosen),
					release_warehouse: values.release_warehouse,
				},
				freeze: true,
				freeze_message: __("Releasing quarantined stock..."),
				callback: (r) => {
					const released = r.message || [];
					if (!released.length) return;

					dialog.hide();
					frappe.show_alert({
						message: __("{0} Quality Control Release(s) submitted", [released.length]),
						indicator: "green",
					});
					if (released.length === 1) {
						frappe.set_route("Form", "Stock Entry", released[0]);
					} else {
						frappe.set_route("List", "Stock Entry", { name: ["in", released] });
					}
				},
			});
		},
	});
	dialog.show();
};

erpnext.utils.pick_lots_to_inspect = function (lots) {
	const dialog = new frappe.ui.Dialog({
		title: __("Create Quality Inspections"),
		size: "large",
		fields: [
			{
				fieldtype: "Table",
				fieldname: "lots",
				label: __("Awaiting Inspection"),
				cannot_add_rows: true,
				cannot_delete_rows: true,
				in_place_edit: true,
				data: lots.map((lot) => ({
					name: lot.name,
					item_code: lot.item_code,
					batch_no: lot.batch_no,
					qty: flt(lot.received_qty) - flt(lot.decided_qty),
				})),
				fields: erpnext.utils.lot_selection_columns(),
			},
		],
		primary_action_label: __("Create"),
		primary_action(values) {
			const chosen = (values.lots || []).filter((row) => row.__checked).map((row) => row.name);
			if (!chosen.length) {
				frappe.msgprint(__("Select at least one Quality Control Lot."));
				return;
			}

			frappe.call({
				method: "erpnext.stock.doctype.quality_control_lot.quality_control_lot.make_inspections_for_lots",
				args: { lots: JSON.stringify(chosen) },
				freeze: true,
				freeze_message: __("Creating Quality Inspections..."),
				callback: (r) => {
					const created = r.message || [];
					if (!created.length) return;

					dialog.hide();
					frappe.show_alert({
						message: __("{0} Quality Inspection(s) created", [created.length]),
						indicator: "green",
					});
					if (created.length === 1) {
						frappe.set_route("Form", "Quality Inspection", created[0]);
					} else {
						frappe.set_route("List", "Quality Inspection", { name: ["in", created] });
					}
				},
			});
		},
	});
	dialog.show();
};

erpnext.utils.add_apply_inspection_outcome_button = function (frm) {
	// On a draft receiving document whose rows were inspected without
	// quarantine (Block / Warn), apply the verdict to the rows: rejected
	// count into Rejected Qty, rejected serials into the rejected serial
	// field. The proposal stays editable.
	if (frm.doc.docstatus !== 0) return;
	if (!(frm.doc.items || []).some((row) => row.quality_inspection)) return;

	frm.add_custom_button(
		__("Inspection Outcome"),
		() => {
			frappe.call({
				method: "erpnext.stock.services.quality_trigger_resolution.get_inspection_outcomes",
				args: { doc: frm.doc },
				freeze: true,
				callback: (r) => {
					const outcomes = r.message || [];
					if (!outcomes.length) {
						frappe.show_alert({
							message: __("Every row already matches its inspection outcome."),
							indicator: "blue",
						});
						return;
					}
					for (const outcome of outcomes) {
						const row = (frm.doc.items || []).find((item) => item.idx === outcome.idx);
						if (!row) continue;
						for (const field of [
							"rejected_qty",
							"qty",
							"serial_no",
							"rejected_serial_no",
							"rejected_warehouse",
						]) {
							if (outcome[field] !== undefined) {
								frappe.model.set_value(row.doctype, row.name, field, outcome[field]);
							}
						}
					}
					frappe.show_alert({
						message: __("Inspection outcome applied to {0} row(s).", [outcomes.length]),
						indicator: "green",
					});
				},
			});
		},
		__("Apply")
	);
};

erpnext.utils.get_quality_indicator = function (doc) {
	// quality overrides the list pill only while it is the thing that matters;
	// once resolved (Released / Inspection Completed) the normal pill returns
	if (doc.quality_status === "Under Inspection") {
		return [__("Under Inspection"), "orange", "quality_status,=,Under Inspection"];
	}
	if (doc.quality_status === "Awaiting Release") {
		return [__("Awaiting Release"), "yellow", "quality_status,=,Awaiting Release"];
	}
	if (doc.quality_status === "Partially Released") {
		return [__("Partially Released"), "yellow", "quality_status,=,Partially Released"];
	}
	if (doc.quality_status === "Rejected") {
		return [__("Quality Rejected"), "red", "quality_status,=,Rejected"];
	}
	return null;
};

erpnext.utils.task_priority_html = function (priority) {
	if (!priority) return "";
	const icons = {
		Urgent: "priority-urgent",
		High: "priority-high",
		Medium: "priority-medium",
		Low: "priority-low",
	};
	const icon = icons[priority]
		? frappe.utils.icon(icons[priority], "sm", "", "", "mr-2 text-ink-gray-7", true)
		: "";
	const label = frappe.utils.escape_html(__(priority));
	return `<span class="inline-flex items-center whitespace-nowrap">${icon}<span>${label}</span></span>`;
};
