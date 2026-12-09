erpnext.SerialBatchPackageSelector = class SerialNoBatchBundleUpdate {
	constructor(frm, item, callback) {
		this.frm = frm;
		this.item = item;
		this.callback = callback;
		this.serial_field = this.item.is_rejected ? "rejected_serial_no" : "serial_no";
		this.bundle = this.item?.is_rejected
			? this.item.rejected_serial_and_batch_bundle
			: this.item.serial_and_batch_bundle;

		this.init();
	}

	async init() {
		try {
			this.based_on = await erpnext.stock.get_pick_serial_batch_based_on();
		} catch (e) {
			this.based_on = "FIFO";
		}

		await this.make();
		this.render_data();
	}

	async make() {
		let label = this.item?.has_serial_no ? __("Serial Nos") : __("Batch Nos");
		let primary_label = this.bundle ? __("Update") : __("Add");

		if (this.item?.has_serial_no && this.item?.has_batch_no) {
			label = __("Serial Nos / Batch Nos");
		}

		primary_label += " " + label;

		this.dialog = new frappe.ui.Dialog({
			title: this.item?.title || primary_label,
			size: "large",
			fields: this.get_dialog_fields(),
			primary_action_label: primary_label,
			primary_action: () => this.update_bundle_entries(),
			secondary_action_label: __("Edit Full Form"),
			secondary_action: () => this.edit_full_form(),
		});

		let qty = this.item.stock_qty || this.item.transfer_qty || this.item.qty;

		if (this.item?.is_rejected) {
			qty = flt(
				this.item.rejected_qty * flt(this.item.conversion_factor || 1),
				precision("stock_qty", this.item)
			);
		}

		qty = Math.abs(qty);
		this.qty = qty;
		this.warehouse = this.get_warehouse();
		this.keep_initial_rows = this.has_initial_rows();
		if (qty > 0) {
			await this.dialog.set_value("qty", qty);
		}
		await this.set_initial_entries(qty);

		this.dialog.show();
		this.dialog.fields_dict.batch_row_range?.$input?.on(
			"input",
			frappe.utils.debounce(() => this.update_batch_range_field(), 200)
		);
		this.$scan_btn = this.dialog.$wrapper.find(".link-btn");
		this.$scan_btn.css("display", "inline");
	}

	async set_initial_entries(qty) {
		if (this.bundle) return;

		const serial_nos = (this.item[this.serial_field] || "")
			.split(/[\n,]+/)
			.map((number) => number.trim())
			.filter(Boolean);
		const batch_no = this.item.batch_no;
		let batch_number;
		if (batch_no) {
			const numbers = await frappe.xcall(
				"erpnext.stock.doctype.serial_and_batch_bundle.api.get_serial_batch_numbers",
				{ item_code: this.item.item_code, doctype: "Batch", names: [batch_no] },
				"GET"
			);
			batch_number = numbers[batch_no];
			if (!batch_number) {
				frappe.throw(__("Please select a valid Batch No for this Item in the transaction row"));
			}
			frappe.utils.add_link_title("Batch", batch_no, batch_number);
		}

		if (serial_nos.length) {
			const table = this.dialog.fields_dict.entries;
			table.df.data = serial_nos.map((serial_no) => ({
				serial_number: serial_no,
				batch_no,
				qty: 1,
				from_item_row: true,
			}));
			table.grid.refresh();
			this.dialog.set_value("enter_manually", 0);
			this.dialog.refresh_dependency();
		} else if (batch_no) {
			this.set_data([{ batch_no, qty }]);
		}
	}

	get_serial_no_filters() {
		let warehouse =
			this.item?.type_of_transaction === "Outward" ? this.item.warehouse || this.item.s_warehouse : "";

		if (this.frm.doc.doctype === "Stock Entry") {
			warehouse = this.item.s_warehouse || this.item.t_warehouse;
		}

		if (!warehouse && this.frm.doc.doctype === "Stock Reconciliation") {
			warehouse = this.get_warehouse();
		}

		return {
			item_code: this.item.item_code,
			warehouse: ["=", warehouse],
		};
	}

	get_dialog_fields() {
		let fields = [
			{
				fieldname: "item_code",
				read_only: 1,
				fieldtype: "Link",
				options: "Item",
				label: __("Item Code"),
				default: this.item.item_code,
			},
		];

		fields.push({
			fieldtype: "Link",
			fieldname: "warehouse",
			label: __("Warehouse"),
			options: "Warehouse",
			default: this.get_warehouse(),
			onchange: () => {
				if (this.item?.is_rejected) {
					this.item.rejected_warehouse = this.dialog.get_value("warehouse");
				} else {
					this.item.warehouse = this.dialog.get_value("warehouse");
				}

				this.get_auto_data();
			},
			get_query: () => {
				return {
					query: "erpnext.controllers.queries.warehouse_query",
					filters: [
						["Bin", "item_code", "=", this.item.item_code],
						["Warehouse", "is_group", "=", 0],
						["Warehouse", "company", "=", this.frm.doc.company],
					],
				};
			},
		});

		if (this.frm.doc.doctype === "Stock Entry" && this.frm.doc.purpose === "Manufacture") {
			fields.push({
				fieldtype: "Column Break",
			});

			fields.push({
				fieldtype: "Link",
				fieldname: "work_order",
				label: __("For Work Order"),
				options: "Work Order",
				read_only: 1,
				default: this.frm.doc.work_order,
			});

			fields.push({
				fieldtype: "Section Break",
			});
		}

		fields.push({
			fieldtype: "Column Break",
		});

		if (this.item.has_serial_no) {
			fields.push({
				fieldtype: "Data",
				options: "Barcode",
				fieldname: "scan_serial_no",
				label: __("Scan Serial No"),
				get_query: () => {
					return {
						filters: this.get_serial_no_filters(),
					};
				},
				onchange: () => this.scan_barcode_data(),
			});
		}

		if (this.item.has_batch_no && !this.item.has_serial_no) {
			fields.push({
				fieldtype: "Data",
				options: "Barcode",
				fieldname: "scan_batch_no",
				label: __("Scan Batch No"),
				onchange: () => this.scan_barcode_data(),
			});
		}

		if (this.item?.type_of_transaction === "Outward") {
			fields = [...this.get_filter_fields(), ...fields, ...this.get_attach_field()];
		} else {
			fields = [...fields, ...this.get_attach_field()];
		}

		if (this.can_bulk_assign_batch()) {
			fields = [...fields, ...this.get_bulk_batch_fields()];
		}

		fields.push({
			fieldtype: "Section Break",
			depends_on: "eval:doc.enter_manually !== 1 || doc.entries?.length > 0",
		});

		fields.push({
			fieldname: "entries",
			fieldtype: "Table",
			allow_bulk_edit: true,
			depends_on: "eval:doc.enter_manually !== 1 || doc.entries?.length > 0",
			data: [],
			fields: this.get_dialog_table_fields(),
		});

		return fields;
	}

	get_attach_field() {
		let me = this;
		let label = this.item?.has_serial_no ? __("Serial Nos") : __("Batch Nos");
		let primary_label = this.bundle ? __("Update") : __("Add");

		if (this.item?.has_serial_no && this.item?.has_batch_no) {
			label = __("Serial Nos / Batch Nos");
		}

		let fields = [];
		if (this.item.has_serial_no && this.item?.type_of_transaction !== "Outward") {
			fields.push({
				fieldtype: "Check",
				label: __("Enter Manually"),
				fieldname: "enter_manually",
				default: 1,
				depends_on: "eval:doc.import_using_csv_file !== 1",
				change() {
					if (me.dialog.get_value("enter_manually")) {
						me.dialog.set_value("import_using_csv_file", 0);
					}
				},
			});
		}

		fields = [
			...fields,
			{
				fieldtype: "Check",
				label: __("Import Using CSV file"),
				fieldname: "import_using_csv_file",
				depends_on: "eval:doc.enter_manually !== 1",
				default: !this.item.has_serial_no || this.item?.type_of_transaction === "Outward" ? 1 : 0,
				hidden: this.item?.type_of_transaction === "Outward",
				change() {
					if (me.dialog.get_value("import_using_csv_file")) {
						me.dialog.set_value("enter_manually", 0);
					}
				},
			},
			{
				fieldtype: "Section Break",
				depends_on: "eval:doc.import_using_csv_file === 1",
				label: __("{0} {1} via CSV File", [primary_label, label]),
			},
			{
				fieldtype: "Button",
				fieldname: "download_csv",
				label: __("Download CSV Template"),
				click: () => this.download_csv_file(),
			},
			{
				fieldtype: "Column Break",
			},
			{
				fieldtype: "Attach",
				fieldname: "attach_serial_batch_csv",
				label: __("Attach CSV File"),
				onchange: () => this.upload_csv_file(),
			},
		];

		if (this.item?.has_serial_no && this.item?.type_of_transaction !== "Outward") {
			fields = [
				...fields,
				{
					fieldtype: "Section Break",
					label: __("{0} {1} Manually", [primary_label, label]),
					depends_on: "eval:doc.enter_manually === 1",
				},
				{
					fieldtype: "Data",
					label: __("Serial No Range"),
					fieldname: "serial_no_range",
					depends_on: "eval:doc.enter_manually === 1 && !doc.serial_no_series",
					description: __('"SN-01::10" for "SN-01" to "SN-10"'),
					onchange: () => {
						this.set_serial_nos_from_range();
					},
				},
			];
		}

		if (this.item?.has_serial_no && this.item?.type_of_transaction !== "Outward") {
			fields = [
				...fields,
				{
					fieldtype: "Column Break",
					depends_on: "eval:doc.enter_manually === 1",
				},
				{
					fieldtype: "Small Text",
					label: __("Enter Serial Nos"),
					fieldname: "upload_serial_nos",
					depends_on: "eval:doc.enter_manually === 1",
					description: __("Enter each serial no in a new line"),
				},
			];
		}

		return fields;
	}

	set_serial_nos_from_range() {
		const serial_no_range = this.dialog.get_value("serial_no_range");

		if (!serial_no_range) {
			return;
		}

		const serial_nos = erpnext.stock.utils.get_serial_range(serial_no_range, "::");

		if (serial_nos) {
			this.dialog.set_value("upload_serial_nos", serial_nos.join("\n"));
		}
	}

	download_csv_file() {
		let csvFileData = ["Serial No"];

		if (this.item.has_serial_no && this.item.has_batch_no) {
			csvFileData = ["Serial No", "Batch No", "Quantity"];
		} else if (this.item.has_batch_no) {
			csvFileData = ["Batch No", "Quantity"];
		}

		const method = `/api/method/erpnext.stock.doctype.serial_and_batch_bundle.csv_import.download_blank_csv_template?content=${encodeURIComponent(
			JSON.stringify(csvFileData)
		)}`;
		const w = window.open(frappe.urllib.get_full_url(method));
		if (!w) {
			frappe.msgprint(__("Please enable pop-ups"));
		}
	}

	async upload_csv_file() {
		const file_path = this.dialog.get_value("attach_serial_batch_csv");
		const [serials, batches] = file_path
			? await frappe.xcall(
					"erpnext.stock.doctype.serial_and_batch_bundle.csv_import.read_serial_batch_csv",
					{ file_path },
					"GET"
			  )
			: [[], []];
		if (file_path !== this.dialog.get_value("attach_serial_batch_csv")) return;

		const table = this.dialog.fields_dict.entries;
		const rows = serials.length ? serials : batches;
		table.df.data = [
			...table.df.data.filter((row) => !row.from_csv),
			...rows.map((row) => ({
				serial_number: row.serial_no,
				batch_number: row.batch_no,
				qty: Math.abs(flt(row.qty)),
				from_csv: true,
			})),
		];
		table.grid.refresh();
		this.dialog.refresh_dependency();
		this.update_batch_range_field();
	}

	get_filter_fields() {
		return [
			{
				fieldtype: "Section Break",
				label: __("Auto Fetch"),
			},
			{
				fieldtype: "Float",
				fieldname: "qty",
				label: __("Qty to Fetch"),
				onchange: () => this.get_auto_data(),
			},
			{
				fieldtype: "Column Break",
			},
			{
				fieldtype: "Select",
				options: ["FIFO", "LIFO", "Expiry"],
				default: this.based_on,
				fieldname: "based_on",
				label: __("Fetch Based On"),
				onchange: () => this.get_auto_data(),
			},
			{
				fieldtype: "Section Break",
			},
		];
	}

	get_batch_qty(batch_no, callback) {
		let warehouse = this.item.s_warehouse || this.item.t_warehouse || this.item.warehouse;
		frappe.call({
			method: "erpnext.stock.doctype.batch.batch.get_batch_qty",
			type: "GET",
			args: {
				batch_no: batch_no,
				warehouse: warehouse,
				item_code: this.item.item_code,
				posting_date: this.frm.doc.posting_date,
				posting_time: this.frm.doc.posting_time,
			},
			callback: (r) => {
				if (r.message) {
					callback(flt(r.message));
				}
			},
		});
	}

	get_dialog_table_fields() {
		let fields = [];
		let me = this;

		if (this.item.has_serial_no) {
			fields.push({
				fieldtype: "Link",
				options: "Serial No",
				fieldname: "serial_no",
				label: __("Serial No"),
				in_list_view: 1,
				formatter: (value, df, options, doc) =>
					this.format_number(value, df, options, doc, "serial_number"),
				change() {
					if (this.doc.serial_no) delete this.doc.serial_number;
				},
				get_query: () => {
					return {
						filters: this.get_serial_no_filters(),
					};
				},
			});
		}

		let batch_fields = [];
		if (this.item.has_batch_no) {
			batch_fields = [
				{
					fieldtype: "Link",
					options: "Batch",
					fieldname: "batch_no",
					label: __("Batch No"),
					in_list_view: 1,
					formatter: (value, df, options, doc) =>
						this.format_number(value, df, options, doc, "batch_number"),
					get_route_options_for_new_doc: () => {
						return {
							item: this.item.item_code,
						};
					},
					change() {
						let doc = this.doc;
						if (doc.batch_no) delete doc.batch_number;
						if (!doc.qty && me.item.type_of_transaction === "Outward") {
							me.get_batch_qty(doc.batch_no, (qty) => {
								doc.qty = qty;
								this.grid.set_value("qty", qty, doc);
							});
						}
					},
					get_query: () => this.get_batch_query(),
				},
			];

			if (!this.item.has_serial_no) {
				batch_fields.push({
					fieldtype: "Float",
					fieldname: "qty",
					label: __("Quantity"),
					in_list_view: 1,
				});
			}
		}

		fields = [...fields, ...batch_fields];

		fields.push({
			fieldtype: "Data",
			fieldname: "name",
			label: __("Name"),
			hidden: 1,
		});

		return fields;
	}

	format_number(value, df, options, doc, number_field) {
		return value
			? frappe.form.formatters.Link(value, df, options, doc)
			: frappe.utils.escape_html(doc?.[number_field] || "");
	}

	get_batch_query() {
		let is_inward = false;
		if (
			(["Purchase Receipt", "Purchase Invoice"].includes(this.frm.doc.doctype) &&
				!this.frm.doc.is_return) ||
			(this.frm.doc.doctype === "Stock Entry" && !this.item.s_warehouse)
		) {
			is_inward = true;
		}

		return {
			query: "erpnext.controllers.queries.get_batch_no",
			filters: {
				item_code: this.item.item_code,
				warehouse: this.item.s_warehouse || this.item.t_warehouse || this.item.warehouse,
				is_inward: is_inward,
				posting_date: this.frm.doc.posting_date,
				posting_time: this.frm.doc.posting_time,
				include_expired_batches: this.include_expired_batches(),
			},
		};
	}

	can_bulk_assign_batch() {
		// Only for inward: outgoing serial nos already belong to a batch.
		return (
			this.item.has_serial_no && this.item.has_batch_no && this.item?.type_of_transaction !== "Outward"
		);
	}

	get_bulk_batch_fields() {
		// Lets the user pick a batch once and apply it to many serial no rows
		// instead of selecting the same batch on every row.
		return [
			{
				fieldtype: "Section Break",
				label: __("Assign Batch to Serial Nos"),
				depends_on: "eval:doc.entries?.length > 0",
			},
			{
				fieldtype: "Link",
				options: "Batch",
				fieldname: "bulk_batch_no",
				label: __("Batch No"),
				get_route_options_for_new_doc: () => {
					return {
						item: this.item.item_code,
					};
				},
				get_query: () => this.get_batch_query(),
			},
			{
				fieldtype: "Column Break",
			},
			{
				fieldtype: "Data",
				fieldname: "batch_row_range",
				label: __("Row Numbers"),
				description: this.get_row_numbers_hint(),
				onchange: () => this.update_batch_range_field(),
			},
			{
				fieldtype: "Column Break",
			},
			{
				fieldtype: "Button",
				fieldname: "apply_batch_to_rows",
				label: __("Apply Batch to Rows"),
				click: () => this.apply_batch_to_rows(),
			},
		];
	}

	add_serial_rows_for_batch(serial_nos) {
		// Show the entered serial nos as rows so batches can be assigned before saving.
		const table = this.dialog.fields_dict.entries;
		table.df.data = serial_nos.map((serial_number) => ({ serial_number, qty: 1 }));
		table.grid.refresh();
		this.dialog.set_value("enter_manually", 0);
		// The rows now hold these serial nos; clear the inputs so they are not staged again.
		this.dialog.set_value("serial_no_range", "");
		this.dialog.set_value("upload_serial_nos", "");
		this.dialog.refresh_dependency();
		this.update_batch_range_field();

		frappe.show_alert({
			message: __("Serial Nos added. Assign a Batch No to the rows, then click {0}.", [
				this.dialog.get_primary_btn().text().trim(),
			]),
			indicator: "blue",
		});
	}

	get_row_numbers_hint() {
		return __(
			'Row numbers from the table below, not Serial Nos. e.g. "1::50" = rows 1 to 50. Leave empty for the selected rows, or all rows.'
		);
	}

	parse_row_numbers(row_range, total_rows) {
		// Accept only "N" or "N::M" with whole row numbers within the table
		const match = row_range.match(/^(\d+)\s*(?:::\s*(\d+))?$/);
		const from_row = match ? cint(match[1]) : 0;
		const to_row = match ? cint(match[2] || match[1]) : 0;

		if (from_row < 1 || from_row > to_row || to_row > total_rows) {
			return null;
		}

		return { from_row, to_row };
	}

	get_serial(row) {
		return row?.serial_no || row?.serial_number || "";
	}

	get_serial_pattern(data) {
		// e.g. SN62837-101 ... SN62837-200 -> { prefix: "SN62837-", from: 101, to: 200 }.
		// Returns null when the serial nos do not share a prefix followed by a number.
		if (!data.length) return null;

		let prefix = null;
		const numbers = [];
		for (const row of data) {
			const match = this.get_serial(row).match(/^(.*?)(\d+)$/);
			if (!match || (prefix !== null && match[1] !== prefix)) return null;
			prefix = match[1];
			numbers.push(cint(match[2]));
		}

		const from = Math.min(...numbers);
		const to = Math.max(...numbers);
		return {
			prefix,
			from,
			to,
			first_serial: this.get_serial(data[numbers.indexOf(from)]),
			last_serial: this.get_serial(data[numbers.indexOf(to)]),
		};
	}

	get_serial_number(row, pattern) {
		return cint(this.get_serial(row).slice(pattern.prefix.length));
	}

	parse_serial_range(text, pattern) {
		// Accept "101::150", "101", or full serial nos like "SN62837-101::SN62837-150"
		const parts = text.split("::").map((part) => {
			part = part.trim();
			if (part.toLowerCase().startsWith(pattern.prefix.toLowerCase())) {
				part = part.slice(pattern.prefix.length);
			}
			return part;
		});

		if (parts.length > 2 || parts.some((part) => !/^\d+$/.test(part))) return null;

		const from = cint(parts[0]);
		const to = cint(parts[1] ?? parts[0]);
		return from <= to ? { from, to } : null;
	}

	get_rows_in_serial_range(data, range, pattern) {
		return data.filter((row) => {
			const number = this.get_serial_number(row, pattern);
			return number >= range.from && number <= range.to;
		});
	}

	update_batch_range_field() {
		// Use serial nos when they share a prefix (type only the numbers), else row numbers
		const field = this.dialog.fields_dict.batch_row_range;
		if (!field) return;

		const data = this.dialog.fields_dict.entries.df.data || [];
		const pattern = this.get_serial_pattern(data);
		if (!pattern) {
			field.set_label(__("Row Numbers"));
			field.$input?.attr("placeholder", "1::50");
			return this.update_row_numbers_preview();
		}

		const esc = frappe.utils.escape_html;
		const prefix = esc(pattern.prefix);
		const available =
			data.length > 1
				? __("Available: {0} to {1}.", [
						esc(pattern.first_serial).bold(),
						esc(pattern.last_serial).bold(),
				  ])
				: __("Available: {0}.", [esc(this.get_serial(data[0])).bold()]);

		field.set_label(__("Serial Nos"));
		field.$input?.attr("placeholder", `${pattern.from}::${pattern.to}`);

		const text = (field.$input?.val() ?? this.dialog.get_value("batch_row_range") ?? "").trim();
		let description = __(
			"{0} Type the numbers after {1}, e.g. {2}. Leave empty for the selected rows, or all rows.",
			[available, prefix.bold(), `${pattern.from}::${pattern.to}`]
		);

		if (text) {
			const range = this.parse_serial_range(text, pattern);
			const rows = range ? this.get_rows_in_serial_range(data, range, pattern) : [];

			if (!range) {
				description = __("Type the numbers after {0}, e.g. {1}. {2}", [
					prefix.bold(),
					`${pattern.from}::${pattern.to}`,
					available,
				]);
			} else if (!rows.length) {
				description = __("No Serial Nos in this range. {0}", [available]);
			} else if (rows.length === 1) {
				description = __("{0} (1 Serial No)", [esc(this.get_serial(rows[0])).bold()]);
			} else {
				const numbers = rows.map((row) => this.get_serial_number(row, pattern));
				const first = rows[numbers.indexOf(Math.min(...numbers))];
				const last = rows[numbers.indexOf(Math.max(...numbers))];
				description = __("{0} → {1} ({2} Serial Nos)", [
					esc(this.get_serial(first)).bold(),
					esc(this.get_serial(last)).bold(),
					rows.length,
				]);
			}
		}

		field.set_description(description);
	}

	update_row_numbers_preview() {
		// Show which serial nos the entered row numbers cover
		const field = this.dialog.fields_dict.batch_row_range;
		if (!field) return;

		const data = this.dialog.fields_dict.entries.df.data || [];
		const row_range = (field.$input?.val() ?? this.dialog.get_value("batch_row_range") ?? "").trim();
		let description = this.get_row_numbers_hint();

		if (row_range) {
			const range = this.parse_row_numbers(row_range, data.length);
			const serial = (row) => frappe.utils.escape_html(row?.serial_no || row?.serial_number || "");

			if (!range) {
				const beyond_table = (row_range.match(/\d+/g) || []).some((n) => cint(n) > data.length);
				description = beyond_table
					? __('Only {0} rows in the table. Enter row numbers between 1 and {0}, e.g. "1::50".', [
							data.length,
					  ])
					: __('Enter row numbers between 1 and {0}, e.g. "1::50".', [data.length]);
			} else if (range.from_row === range.to_row) {
				description = __("Row {0}: {1}", [range.from_row, serial(data[range.from_row - 1]).bold()]);
			} else {
				description = __("Rows {0} to {1}: {2} → {3} ({4} Serial Nos)", [
					range.from_row,
					range.to_row,
					serial(data[range.from_row - 1]).bold(),
					serial(data[range.to_row - 1]).bold(),
					range.to_row - range.from_row + 1,
				]);
			}
		}

		field.set_description(description);
	}

	get_rows_for_batch() {
		const data = this.dialog.fields_dict.entries.df.data || [];
		const row_range = (this.dialog.get_value("batch_row_range") || "").trim();

		if (row_range) {
			const pattern = this.get_serial_pattern(data);
			if (pattern) {
				const serial_range = this.parse_serial_range(row_range, pattern);
				const rows = serial_range ? this.get_rows_in_serial_range(data, serial_range, pattern) : [];
				if (!rows.length) {
					frappe.throw(
						__("No Serial Nos match {0}. Available: {1} to {2}.", [
							frappe.utils.escape_html(row_range).bold(),
							frappe.utils.escape_html(pattern.first_serial),
							frappe.utils.escape_html(pattern.last_serial),
						])
					);
				}
				return rows;
			}

			const range = this.parse_row_numbers(row_range, data.length);
			if (!range) {
				frappe.throw(
					__(
						'Invalid Row Numbers {0}. Enter row numbers from the table, between 1 and {1}, e.g. "1::50".',
						[frappe.utils.escape_html(row_range).bold(), data.length]
					)
				);
			}

			return data.slice(range.from_row - 1, range.to_row);
		}

		const selected = this.dialog.fields_dict.entries.grid.get_selected_children();
		return selected.length ? selected : data;
	}

	apply_batch_to_rows() {
		const batch_no = this.dialog.get_value("bulk_batch_no");
		if (!batch_no) {
			frappe.throw(__("Please select a Batch No"));
		}

		const rows = this.get_rows_for_batch();
		if (!rows?.length) {
			frappe.throw(__("Please add at least one Serial No"));
		}

		rows.forEach((row) => {
			row.batch_no = batch_no;
			// Same as picking the batch on the row: the selected batch replaces any typed batch number.
			delete row.batch_number;
		});

		this.dialog.fields_dict.entries.grid.refresh();

		// Batch names can be hashes; show the user-facing batch number.
		const batch_label = frappe.utils.get_link_title("Batch", batch_no) || batch_no;
		frappe.show_alert({
			message: __("Batch {0} applied to {1} row(s)", [
				frappe.utils.escape_html(batch_label).bold(),
				rows.length,
			]),
			indicator: "green",
		});
	}

	include_expired_batches() {
		return (
			this.frm.doc.doctype === "Stock Reconciliation" ||
			(this.frm.doc.doctype === "Stock Entry" &&
				["Material Receipt", "Material Transfer", "Material Issue"].includes(this.frm.doc.purpose))
		);
	}

	get_auto_data() {
		let { qty, based_on } = this.dialog.get_values();

		// opening the dialog sets these fields; keep the rows it opens with until one of them changes
		const is_unchanged =
			qty === this.qty &&
			(this.dialog.get_value("warehouse") || this.warehouse) === this.warehouse &&
			(based_on || this.based_on) === this.based_on;
		if (this.keep_initial_rows && is_unchanged) {
			return;
		}
		this.keep_initial_rows = false;

		if (!based_on) {
			based_on = this.based_on;
		}

		let warehouse = this.item.warehouse || this.item.s_warehouse;
		if (this.item?.is_rejected) {
			warehouse = this.item.rejected_warehouse;
		}

		if (qty) {
			frappe.call({
				method: "erpnext.stock.doctype.serial_and_batch_bundle.api.get_auto_data",
				type: "GET",
				args: {
					item_code: this.item.item_code,
					warehouse: warehouse,
					has_serial_no: this.item.has_serial_no,
					has_batch_no: this.item.has_batch_no,
					qty: qty,
					based_on: based_on,
					posting_date: this.frm.doc.posting_date,
					posting_time: this.frm.doc.posting_time,
					scio_detail: this.item.scio_detail,
				},
				callback: async (r) => {
					if (r.message) {
						await erpnext.utils.load_serial_batch_titles(this.item.item_code, r.message);
						const table = this.dialog.fields_dict.entries;
						table.df.data = [
							...r.message,
							...table.df.data.filter(
								(row) =>
									(row.serial_number || row.batch_number || row.from_csv) &&
									!row.from_item_row
							),
						];
						table.grid.refresh();
					}
				},
			});
		}
	}

	async scan_barcode_data() {
		const doctype = this.item.has_serial_no ? "Serial No" : "Batch";
		const scan_field = this.item.has_serial_no ? "scan_serial_no" : "scan_batch_no";
		const number = this.dialog.get_value(scan_field)?.trim();
		if (!number) return;

		this.dialog.set_value(scan_field, "");
		this.dialog.set_value("enter_manually", 0);
		this.pending_scans = (this.pending_scans || 0) + 1;
		this.dialog.get_primary_btn().prop("disabled", true);
		try {
			const record = await frappe.xcall(
				"erpnext.stock.doctype.serial_and_batch_bundle.api.get_serial_batch_scan",
				{ item_code: this.item.item_code, number, doctype },
				"GET"
			);
			if (!record.name && this.item.type_of_transaction === "Outward") {
				frappe.throw(
					__("{0} {1} does not exist for Item {2}", [
						__(doctype),
						frappe.utils.escape_html(number),
						frappe.utils.escape_html(this.item.item_code),
					])
				);
			}
			if (record.name) {
				frappe.utils.add_link_title(doctype, record.name, record.serial_no || record.batch_id);
			}
			if (record.batch_no && !frappe.utils.get_link_title("Batch", record.batch_no)) {
				await frappe.utils.fetch_link_title("Batch", record.batch_no);
			}
			this.update_serial_batch_no(number, record);
		} finally {
			this.pending_scans -= 1;
			this.dialog.get_primary_btn().prop("disabled", this.pending_scans > 0);
		}
	}

	update_serial_batch_no(number, record) {
		const fieldname = this.item.has_serial_no ? "serial_no" : "batch_no";
		const number_field = this.item.has_serial_no ? "serial_number" : "batch_number";
		const entries = this.dialog.fields_dict.entries;
		const known_numbers = [number, record.serial_no, record.batch_id]
			.filter(Boolean)
			.map((value) => value.toLowerCase());
		const existing_row = entries.df.data.find(
			(row) =>
				(record.name && row[fieldname] === record.name) ||
				known_numbers.includes(row[number_field]?.trim().toLowerCase())
		);

		if (existing_row) {
			if (this.item.has_serial_no) {
				frappe.show_alert({
					message: __("Serial No {0} already added", [frappe.utils.escape_html(number)]),
					indicator: "orange",
				});
			} else {
				existing_row.qty = flt(existing_row.qty) + 1;
			}
		} else if (record.name) {
			entries.df.data.push({ batch_no: record.batch_no, [fieldname]: record.name, qty: 1 });
		} else {
			entries.df.data.push({ [number_field]: number, qty: 1 });
		}

		entries.grid.refresh();
		this.dialog.refresh_dependency();
	}

	update_bundle_entries() {
		if (this.pending_scans) {
			frappe.throw(__("Please wait for barcode scanning to finish"));
		}
		const rows = this.dialog.get_values().entries || [];
		const entries = rows.filter((row) => !row.serial_number && !row.batch_number);
		let csv_entries = rows
			.filter((row) => row.serial_number || row.batch_number)
			.map((row) => ({
				serial_no_id: row.serial_no,
				batch_no_id: row.batch_no,
				serial_no: row.serial_number,
				batch_no: row.batch_number,
				qty: row.qty,
			}));
		let warehouse = this.dialog.get_value("warehouse");
		let upload_serial_nos = this.dialog.get_value("upload_serial_nos");

		if (!entries.length && !csv_entries.length && upload_serial_nos) {
			const serial_nos = upload_serial_nos
				.split(/[\n,]+/)
				.map((number) => number.trim())
				.filter(Boolean);

			if (serial_nos.length && this.can_bulk_assign_batch()) {
				this.add_serial_rows_for_batch(serial_nos);
				return;
			}

			csv_entries = serial_nos.map((serial_no) => ({ serial_no, qty: 1 }));
		}

		if (!entries.length && !csv_entries.length) {
			frappe.throw(__("Please add at least one Serial No / Batch No"));
		}

		if (!warehouse) {
			frappe.throw(__("Please select a Warehouse"));
		}

		if (this.item?.is_rejected && this.item.rejected_warehouse === this.item.warehouse) {
			frappe.throw(__("Rejected Warehouse and Accepted Warehouse cannot be the same."));
		}

		let total_qty = [...entries, ...csv_entries].reduce((total, row) => total + (flt(row.qty) || 1.0), 0);

		if (flt(total_qty, 6) !== flt(this.qty, 6)) {
			const confirm_dialog = frappe.confirm(
				__(
					"<strong>Total qty</strong> of the rows (<strong>{0}</strong>) does not match the <strong>Item Qty</strong> (<strong>{1}</strong>). Qty of the item will be changed to <strong>{0}</strong>. Are you sure want to proceed?",
					[format_number(total_qty), format_number(this.qty)]
				),
				() => this.create_bundle_entries(entries, warehouse, csv_entries)
			);
			confirm_dialog.indicator = "blue";
			confirm_dialog.set_indicator();

			return;
		}

		this.create_bundle_entries(entries, warehouse, csv_entries);
	}

	create_bundle_entries(entries, warehouse, csv_entries = []) {
		frappe
			.call({
				method: "erpnext.stock.doctype.serial_and_batch_bundle.api.add_serial_batch_ledgers",
				args: {
					entries: entries,
					csv_entries: csv_entries,
					child_row: this.item,
					doc: this.frm.doc,
					warehouse: warehouse,
				},
			})
			.then((r) => {
				frappe.run_serially([
					() => this.clear_transaction_fields(),
					() => {
						this.callback && this.callback(r.message);
					},
					() => this.frm.save(),
					() => this.dialog.hide(),
				]);
			});
	}

	clear_transaction_fields() {
		const values = {};
		if (this.item[this.serial_field]) values[this.serial_field] = "";
		const other_serial_field = this.item.is_rejected ? "serial_no" : "rejected_serial_no";
		if (this.item.batch_no && !this.item[other_serial_field]) values.batch_no = "";
		return frappe.model.set_value(this.item.doctype, this.item.name, values);
	}

	edit_full_form() {
		let bundle_id = this.item.serial_and_batch_bundle;
		if (!bundle_id) {
			let _new = frappe.model.get_new_doc("Serial and Batch Bundle", null, null, true);

			_new.item_code = this.item.item_code;
			_new.warehouse = this.get_warehouse();
			_new.has_serial_no = this.item.has_serial_no;
			_new.has_batch_no = this.item.has_batch_no;
			_new.type_of_transaction = this.item.type_of_transaction;
			_new.company = this.frm.doc.company;
			_new.voucher_type = this.frm.doc.doctype;
			bundle_id = _new.name;
		}

		frappe.set_route("Form", "Serial and Batch Bundle", bundle_id);
		this.dialog.hide();
	}

	get_warehouse() {
		if (this.item?.is_rejected) {
			return this.item.rejected_warehouse;
		}

		return this.item?.type_of_transaction === "Outward"
			? this.item.warehouse || this.item.s_warehouse
			: this.item.warehouse || this.item.t_warehouse;
	}

	has_initial_rows() {
		return Boolean(
			this.bundle ||
				this.item[this.serial_field] ||
				this.item.batch_no ||
				(this.frm.doc.is_return && this.frm.doc.return_against)
		);
	}

	render_data() {
		if (!this.bundle && (this.item[this.serial_field] || this.item.batch_no)) return;

		if (this.bundle || (this.frm.doc.is_return && this.frm.doc.return_against)) {
			frappe
				.call({
					method: "erpnext.stock.doctype.serial_and_batch_bundle.api.get_serial_batch_ledgers",
					args: {
						item_code: this.item.item_code,
						name: this.bundle,
						voucher_no: !this.frm.is_new() ? this.item.parent : "",
						child_row: this.frm.doc.is_return ? this.item : "",
					},
				})
				.then(async (r) => {
					if (r.message) {
						await erpnext.utils.load_serial_batch_titles(this.item.item_code, r.message);
						this.set_data(r.message);
					}
				});
		}
	}

	set_data(data) {
		data.forEach((d) => {
			d.qty = Math.abs(d.qty);
			d.name = d.child_row || d.name;
			this.dialog.fields_dict.entries.df.data.push(d);
		});

		this.dialog.fields_dict.entries.grid.refresh();
		if (this.dialog.fields_dict.entries.df.data?.length) {
			this.dialog.set_value("enter_manually", 0);
		}

		this.dialog.refresh_dependency();
		this.update_batch_range_field();
	}
};
