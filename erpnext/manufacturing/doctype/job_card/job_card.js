// Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Job Card", {
	setup(frm) {
		$(frm.wrapper).on("dirty", () => frm.events.keep_one_primary_button(frm));

		frm.set_query("operation", () => ({
			query: "erpnext.manufacturing.doctype.job_card.job_card.get_operations",
			filters: { work_order: frm.doc.work_order },
		}));

		frm.set_query("serial_and_batch_bundle", () => ({
			filters: {
				item_code: frm.doc.production_item,
				voucher_type: frm.doc.doctype,
				voucher_no: ["in", [frm.doc.name, ""]],
				is_cancelled: 0,
			},
		}));

		frm.set_query("item_code", "secondary_items", () => ({
			filters: { disabled: 0 },
		}));

		frm.set_query("operation", "time_logs", () => {
			const operations = (frm.doc.sub_operations || []).map((d) => d.sub_operation);
			return { filters: { name: ["in", operations] } };
		});

		frm.set_query("work_order", () => ({
			filters: { status: ["not in", ["Cancelled", "Closed", "Stopped"]] },
		}));

		frm.events.set_company_filters(frm, "target_warehouse");
		frm.events.set_company_filters(frm, "source_warehouse");
		frm.events.set_company_filters(frm, "wip_warehouse");

		frm.set_query("source_warehouse", "items", () => ({
			filters: { company: frm.doc.company },
		}));

		frm.set_indicator_formatter("sub_operation", (doc) => {
			if (doc.status === "Pending") return "red";
			return doc.status === "Complete" ? "green" : "orange";
		});

		frm.set_query("employee", () => ({
			filters: {
				company: frm.doc.company,
				status: "Active",
			},
		}));
	},

	pending_qty(frm) {
		if (frm.doc.total_completed_qty <= 0.0) {
			frm.doc.pending_qty = 0.0;
			refresh_field("pending_qty");
			frappe.throw(__("Please complete the job first before entering Pending Quantity"));
		}

		if (frm.doc.pending_qty < 0) {
			frappe.throw(__("Pending Quantity cannot be less than 0"));
		}

		const remaining_qty = flt(frm.doc.for_quantity) - flt(frm.doc.total_completed_qty);

		if (remaining_qty < frm.doc.pending_qty) {
			frm.doc.pending_qty = 0.0;
			refresh_field("pending_qty");
			frappe.throw(
				__("Pending Quantity cannot be greater than {0}", [
					get_qty_with_uom(remaining_qty, frm.doc.stock_uom),
				])
			);
		}

		const process_loss_qty = flt(remaining_qty) - flt(frm.doc.pending_qty);
		frm.doc.process_loss_qty = process_loss_qty >= 0 ? process_loss_qty : 0;
		refresh_field("process_loss_qty");
	},

	set_company_filters(frm, fieldname) {
		frm.set_query(fieldname, () => ({
			filters: { company: frm.doc.company },
		}));
	},

	make_fields_read_only(frm) {
		if (frm.doc.docstatus === 1) {
			frm.set_df_property("employee", "read_only", 1);
			frm.set_df_property("time_logs", "read_only", 1);
		}

		if (frm.doc.is_subcontracted) {
			frm.set_df_property("wip_warehouse", "label", __("Supplier Warehouse"));
		}
	},

	set_corrective_job_card_labels(frm) {
		const is_corrective_job_card = Boolean(frm.doc.is_corrective_job_card);

		frm.set_df_property(
			"for_quantity",
			"label",
			is_corrective_job_card ? __("Qty To Correct") : __("Qty To Manufacture")
		);
		frm.set_df_property(
			"total_completed_qty",
			"label",
			is_corrective_job_card ? __("Total Corrected Qty") : __("Total Completed Qty")
		);
	},

	toggle_material_tables(frm) {
		const backflush_based_on_material_transfer =
			frm.doc.__onload?.backflush_raw_materials_based_on === "Material Transferred for Manufacture";
		const show_material_tables =
			backflush_based_on_material_transfer ||
			frm.doc.__onload?.transfer_material_against === "Job Card" ||
			Boolean(frm.doc.track_semi_finished_goods) ||
			Boolean(frm.doc.items?.length) ||
			Boolean(frm.doc.secondary_items?.length);

		frm.toggle_display(
			["section_break_8", "items", "secondary_items_section", "secondary_items"],
			show_material_tables
		);
	},

	track_semi_finished_goods(frm) {
		frm.trigger("toggle_material_tables");
	},

	setup_stock_entry(frm) {
		const { doc } = frm;
		const can_make_stock_entry =
			doc.track_semi_finished_goods &&
			doc.docstatus === 1 &&
			!doc.is_subcontracted &&
			(doc.skip_material_transfer || doc.transferred_qty > 0) &&
			flt(doc.manufactured_qty) + flt(doc.process_loss_qty) <
				flt(doc.for_quantity) - flt(doc.pending_qty);

		if (!can_make_stock_entry) return;

		frm.add_custom_button(
			doc.finished_good ? __("Record Output") : __("Consume Materials"),
			() => frm.events.confirm_record_output(frm),
			null,
			"primary"
		);
	},

	confirm_record_output(frm) {
		const { doc } = frm;
		const message = doc.finished_good
			? __("This makes a Stock Entry that puts {0} made in this Job Card into {1}.", [
					frappe.utils.escape_html(doc.finished_good),
					frappe.utils.escape_html(doc.target_warehouse || __("the target warehouse")),
			  ])
			: __(
					"This makes a Stock Entry that consumes the materials of this Job Card. Their cost goes into the item of the Last Step."
			  );
		const dialog = new frappe.ui.Dialog({
			title: doc.finished_good ? __("Record Output") : __("Consume Materials"),
			fields: [{ fieldtype: "HTML", fieldname: "message", options: `<p>${message}</p>` }],
			primary_action_label: __("Save and Submit"),
			primary_action() {
				dialog.hide();
				frm.events.make_manufacture_stock_entry(frm, 1);
			},
			secondary_action_label: __("Save as Draft"),
			secondary_action() {
				dialog.hide();
				frm.events.make_manufacture_stock_entry(frm, 0);
			},
		});
		dialog.show();
	},

	make_manufacture_stock_entry(frm, submit_entry) {
		frm.call({
			method: "make_stock_entry_for_semi_fg_item",
			args: { auto_submit: submit_entry },
			doc: frm.doc,
			freeze: true,
			callback() {
				frm.reload_doc();
			},
		});
	},

	refresh(frm) {
		const { doc } = frm;
		const has_items = doc.items && doc.items.length;

		// Clear any running timer tick from a previous render.
		if (frm._jcd_timer_interval) {
			clearInterval(frm._jcd_timer_interval);
			frm._jcd_timer_interval = null;
		}

		frm.trigger("make_fields_read_only");
		frm.trigger("set_corrective_job_card_labels");
		frm.trigger("toggle_material_tables");

		if (!frm.is_new() && doc.__onload?.work_order_closed) {
			frm.disable_save();
			return;
		}

		if (doc.is_subcontracted) {
			frm.trigger("make_subcontracting_po");
			return;
		}

		if (doc.docstatus > 0) {
			frm.set_df_property("pending_qty", "read_only", 1);
		}

		const has_stock_entry = !!doc.__onload?.has_stock_entry;
		frm.toggle_enable("for_quantity", !has_stock_entry);

		if (doc.docstatus != 0) {
			frm.fields_dict["time_logs"].grid.update_docfield_property("completed_qty", "read_only", 1);
			frm.fields_dict["time_logs"].grid.update_docfield_property("time_in_mins", "read_only", 1);
		}

		frm.events.setup_material_transfer_buttons(frm, has_items);

		if (doc.docstatus == 1 && !doc.is_corrective_job_card && !doc.track_semi_finished_goods) {
			frm.trigger("setup_corrective_job_card");
		}

		frm.set_query("quality_inspection", () => ({
			query: "erpnext.stock.doctype.quality_inspection.quality_inspection.quality_inspection_query",
			filters: {
				item_code: doc.finished_good || doc.production_item,
				reference_name: doc.name,
			},
		}));

		const is_timer_running = frm.events.setup_job_action_buttons(frm, has_items);

		if (!is_timer_running) {
			frm.trigger("setup_stock_entry");
		}

		frm.events.hold_submit_until_job_is_done(frm, has_items);
		frm.events.keep_one_primary_button(frm);

		frm.trigger("setup_quality_inspection");

		if (doc.work_order) {
			frappe.db.get_value("Work Order", doc.work_order, "transfer_material_against").then((r) => {
				if (r.message.transfer_material_against == "Work Order" && !doc.operation_row_id) {
					frm.set_df_property("items", "hidden", 1);
				}
			});
		}

		const sbb_field = frm.get_docfield("serial_and_batch_bundle");
		if (sbb_field) {
			sbb_field.get_route_options_for_new_doc = () => ({
				item_code: doc.production_item,
				warehouse: doc.wip_warehouse,
				voucher_type: doc.doctype,
			});
		}
	},

	// Adds Material Request and Material Transfer buttons when items need to be transferred.
	setup_material_transfer_buttons(frm, has_items) {
		const { doc } = frm;

		if (frm.is_new() || doc.skip_material_transfer || doc.docstatus >= 2) return;

		const excess_transfer_allowed = doc.__onload.job_card_excess_transfer;
		const to_transfer =
			has_items && doc.items.some((row) => flt(row.transferred_qty) < flt(row.required_qty));
		const to_request = to_transfer && flt(doc.requested_qty) < flt(doc.for_quantity);

		if (has_items && (to_request || excess_transfer_allowed)) {
			frm.add_custom_button(
				__("Material Request"),
				() => frm.trigger("make_material_request"),
				__("Create")
			);
		}

		if (has_items && (to_transfer || excess_transfer_allowed)) {
			frm.add_custom_button(
				__("Material Transfer"),
				() => frm.trigger("make_stock_entry"),
				__("Create")
			);
		}

		const to_return =
			doc.docstatus === 0 &&
			has_items &&
			doc.items.some((row) => flt(row.transferred_qty) > flt(row.consumed_qty));

		if (to_return) {
			frm.add_custom_button(
				__("Return Components"),
				() => frm.trigger("make_stock_return_entry"),
				__("Create")
			);
		}
	},

	keep_one_primary_button(frm) {
		const dashboard = $(frm.fields_dict["job_card_dashboard"].wrapper);
		const has_primary = !!dashboard.find(".btn-primary").length;
		frappe.ui.button
			.dress(frm.page.btn_primary, { variant: has_primary ? "subtle" : "solid" })
			.toggleClass("btn-primary", !has_primary);
	},

	hold_submit_until_job_is_done(frm, has_items) {
		if (frm.doc.docstatus !== 0 || frm.is_new() || frm.is_dirty()) return;

		const steps = frm.events.get_job_steps(frm, has_items);
		if (steps.slice(0, -1).some((step) => !step.done)) {
			frm.page.clear_primary_action();
			frm.dashboard.clear_headline();
		}
	},

	get_job_steps(frm, has_items) {
		const { doc } = frm;
		const needs_move = has_items && !doc.skip_material_transfer && !doc.is_corrective_job_card;
		const steps = [];

		if (needs_move) {
			steps.push({
				label: __("Move Materials"),
				done: !doc.items.some((row) => flt(row.transferred_qty) < flt(row.required_qty)),
			});
		}

		steps.push(
			{ label: __("Start Job"), done: !!doc.time_logs?.length },
			{ label: __("Complete Job"), done: frm.events.is_job_done(frm) },
			{ label: __("Submit"), done: false }
		);

		return steps;
	},

	is_job_done(frm) {
		const { doc } = frm;
		const last_log = doc.time_logs?.[doc.time_logs.length - 1];
		const qty_precision = precision("for_quantity", doc);
		const accounted_qty = flt(doc.total_completed_qty) + flt(doc.process_loss_qty) + flt(doc.pending_qty);
		const needs_end_time = !!doc.__onload?.enforce_time_logs;

		return (
			!!last_log &&
			(!needs_end_time || !!last_log.to_time) &&
			flt(doc.for_quantity) > 0 &&
			flt(accounted_qty, qty_precision) >= flt(doc.for_quantity, qty_precision)
		);
	},

	get_job_steps_html(frm, has_items) {
		const steps = frm.events.get_job_steps(frm, has_items);
		const current = steps.find((step) => !step.done);

		const pills = steps
			.map((step, idx) => {
				const color = step.done ? "green" : step === current ? "blue" : "gray";
				const mark = step.done ? "✓" : `${idx + 1}.`;
				return `<span class="indicator-pill no-indicator-dot ${color}" style="flex-shrink:0;">${mark} ${step.label}</span>`;
			})
			.join(`<span class="text-muted" style="flex-shrink:0;">›</span>`);

		return `<div style="display:flex;align-items:center;gap:6px;overflow-x:auto;margin-bottom:16px;">${pills}</div>`;
	},

	move_materials(frm) {
		frm.call({ method: "get_material_shortages", doc: frm.doc, freeze: true }).then(({ message }) => {
			if (!message?.length) {
				frm.trigger("make_stock_entry");
				return;
			}

			frm.events.show_shortage_dialog(frm, message);
		});
	},

	show_shortage_dialog(frm, shortages) {
		const escape = frappe.utils.escape_html;
		const qty_precision = precision("for_quantity", frm.doc);
		const qty = (value, uom) => `${format_number(value, null, qty_precision)} ${escape(uom || "")}`;
		const rows = shortages
			.map(
				(row) => `<tr>
					<td class="ellipsis">${escape(row.item_code)}</td>
					<td class="ellipsis">${escape(row.warehouse)}</td>
					<td class="text-right">${qty(row.qty_to_move, row.uom)}</td>
					<td class="text-right">${qty(row.available_qty, row.uom)}</td>
					<td class="text-right text-danger">${qty(row.shortage_qty, row.uom)}</td>
				</tr>`
			)
			.join("");

		const dialog = new frappe.ui.Dialog({
			title: __("Not Enough Stock"),
			size: "large",
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "shortages",
					options: `<p>${__(
						"These raw materials are short in their source warehouse, so the transfer cannot be submitted yet."
					)}</p>
						<table class="table table-bordered" style="table-layout:fixed;">
							<thead><tr>
								<th>${__("Item")}</th>
								<th>${__("Source Warehouse")}</th>
								<th class="text-right">${__("To Move")}</th>
								<th class="text-right">${__("In Stock")}</th>
								<th class="text-right">${__("Short")}</th>
							</tr></thead>
							<tbody>${rows}</tbody>
						</table>`,
				},
			],
			primary_action_label: __("Request Missing Materials"),
			primary_action() {
				dialog.hide();
				frm.events.make_material_request(frm, true);
			},
			secondary_action_label: __("Continue to Transfer"),
			secondary_action() {
				dialog.hide();
				frm.trigger("make_stock_entry");
			},
		});
		dialog.show();
	},

	// Renders the dashboard widget (info + timer + action buttons) into job_card_dashboard wrapper.
	// Returns true if the job timer is actively running, so the caller can skip the stock entry button.
	setup_job_action_buttons(frm, has_items) {
		return frm.events.make_dashboard(frm, has_items);
	},

	complete_job_card(frm) {
		const qty_precision = precision("for_quantity", frm.doc);
		let pending_qty = flt(
			frm.doc.for_quantity - frm.doc.total_completed_qty - frm.doc.process_loss_qty,
			qty_precision
		);
		if (frm.doc.pending_qty > 0) {
			pending_qty = frm.doc.pending_qty;
		}
		const completed_qty = get_completable_qty(frm, pending_qty);

		const fields = [
			{
				fieldtype: "Float",
				label: __("Qty to Manufacture in this Cycle"),
				fieldname: "for_quantity",
				reqd: 1,
				default: pending_qty,
				description: __("Completed, Pending and Process Loss quantities must add up to this."),
				change() {
					const dialog = frm.job_completion_dialog;
					const for_quantity = dialog.get_value("for_quantity");
					const completed_qty = get_completable_qty(frm, for_quantity);
					dialog.set_value("completed_qty", completed_qty);
					dialog.set_value("pending_qty", flt(for_quantity - completed_qty, qty_precision));
					dialog.set_value("process_loss_qty", 0);
				},
			},
			{
				fieldtype: "Float",
				label: __("Completed Quantity"),
				fieldname: "completed_qty",
				default: completed_qty,
				change() {
					const dialog = frm.job_completion_dialog;
					const remaining = flt(
						dialog.get_value("for_quantity") -
							dialog.get_value("completed_qty") -
							dialog.get_value("process_loss_qty"),
						qty_precision
					);

					if (remaining < 0 && can_overproduce(frm) && !flt(dialog.get_value("process_loss_qty"))) {
						dialog.set_value("pending_qty", 0);
						return;
					}

					if (remaining < 0) {
						const max_completed_qty = flt(
							dialog.get_value("for_quantity") - dialog.get_value("process_loss_qty"),
							qty_precision
						);
						dialog.set_value("completed_qty", max_completed_qty);
						frappe.throw(
							__("Completed Quantity cannot be greater than {0}", [
								get_qty_with_uom(max_completed_qty, frm.doc.stock_uom),
							])
						);
					}

					if (remaining != dialog.get_value("pending_qty")) {
						dialog.set_value("pending_qty", remaining);
					}
				},
			},
			{
				fieldtype: "Float",
				label: __("Pending Quantity"),
				fieldname: "pending_qty",
				default: flt(pending_qty - completed_qty, qty_precision),
				description: __("Qty left for a later cycle or for another job card."),
				change() {
					const dialog = frm.job_completion_dialog;
					const process_loss_qty = flt(
						dialog.get_value("for_quantity") -
							dialog.get_value("completed_qty") -
							dialog.get_value("pending_qty"),
						qty_precision
					);

					if (process_loss_qty < 0 && can_overproduce(frm) && !dialog.get_value("pending_qty")) {
						return;
					}

					if (process_loss_qty < 0) {
						dialog.set_value("pending_qty", 0);
						frappe.throw(
							__("Pending Quantity cannot be greater than {0}", [
								get_qty_with_uom(
									flt(
										Math.max(
											dialog.get_value("for_quantity") -
												dialog.get_value("completed_qty"),
											0
										),
										qty_precision
									),
									frm.doc.stock_uom
								),
							])
						);
					}

					if (process_loss_qty != dialog.get_value("process_loss_qty")) {
						dialog.set_value("process_loss_qty", process_loss_qty);
					}
				},
			},
			{
				fieldtype: "Float",
				label: __("Process Loss Quantity"),
				fieldname: "process_loss_qty",
				description: __("Qty scrapped in this cycle, nobody will produce it."),
				onchange() {
					const dialog = frm.job_completion_dialog;
					const remaining = flt(
						dialog.get_value("for_quantity") -
							dialog.get_value("completed_qty") -
							dialog.get_value("process_loss_qty"),
						qty_precision
					);

					if (remaining < 0 && !flt(dialog.get_value("process_loss_qty"))) {
						return;
					}

					if (remaining < 0) {
						dialog.set_value("process_loss_qty", 0);
						frappe.throw(
							__("Process Loss Quantity cannot be greater than {0}", [
								get_qty_with_uom(
									flt(
										Math.max(
											dialog.get_value("for_quantity") -
												dialog.get_value("completed_qty"),
											0
										),
										qty_precision
									),
									frm.doc.stock_uom
								),
							])
						);
					}

					if (remaining != dialog.get_value("pending_qty")) {
						dialog.set_value("pending_qty", remaining);
					}
				},
			},
			{
				fieldtype: "Section Break",
			},
		];

		if (frm.doc.sub_operations?.length) {
			fields.push({
				fieldtype: "Link",
				label: __("Sub Operation"),
				fieldname: "sub_operation",
				options: "Operation",
				get_query() {
					const target_qty = flt(
						frm.doc.for_quantity - frm.doc.process_loss_qty,
						precision("for_quantity", frm.doc)
					);
					const pending = frm.doc.sub_operations.filter((d) => flt(d.completed_qty) < target_qty);
					return {
						filters: { name: ["in", pending.map((d) => d.sub_operation)] },
					};
				},
				reqd: 1,
			});
		}

		const last_completed_row = get_last_completed_row(frm.doc.time_logs);
		let last_row = {};
		if (frm.doc.sub_operations?.length && frm.doc.time_logs?.length) {
			last_row = get_last_row(frm.doc.time_logs);
		}

		if (!last_completed_row || !last_completed_row.to_time || !last_row.to_time) {
			fields.push({
				fieldtype: "Datetime",
				label: __("End Time"),
				fieldname: "end_time",
				default: frappe.datetime.system_datetime(),
			});
		}

		frm.job_completion_dialog = frappe.prompt(
			fields,
			(data) => {
				if (data.completed_qty < 0) {
					frappe.throw(__("Completed Quantity cannot be negative"));
				}

				frm.call({
					method: "complete_job_card",
					doc: frm.doc,
					args: {
						qty: data.completed_qty,
						for_quantity: data.for_quantity,
						pending_qty: data.pending_qty,
						process_loss_qty: data.process_loss_qty,
						end_time: data.end_time,
						sub_operation: data.sub_operation,
					},
					callback() {
						frm.reload_doc();
					},
				});
			},
			__("Complete Job"),
			__("Update")
		);
	},

	make_subcontracting_po(frm) {
		if (frm.doc.docstatus === 1 && frm.doc.for_quantity > frm.doc.manufactured_qty) {
			frm.add_custom_button(
				__("Make Subcontracting PO"),
				() => {
					frappe.model.open_mapped_doc({
						method: "erpnext.manufacturing.doctype.job_card.mapper.make_subcontracting_po",
						frm: frm,
					});
				},
				null,
				"primary"
			);
		}
	},

	start_timer(frm, start_time, employees) {
		frm.call({
			method: "start_timer",
			doc: frm.doc,
			args: { start_time, employees },
			callback() {
				frm.reload_doc();
			},
		});
	},

	setup_quality_inspection(frm) {
		const quality_inspection_field = frm.get_docfield("quality_inspection");
		quality_inspection_field.get_route_options_for_new_doc = function (frm) {
			return {
				inspection_type: "In Process",
				reference_type: "Job Card",
				reference_name: frm.doc.name,
				item_code: frm.doc.finished_good || frm.doc.production_item,
				item_serial_no: frm.doc.serial_no ? frm.doc.serial_no.split("\n")[0] : null,
				batch_no: frm.doc.batch_no,
				quality_inspection_template: frm.doc.quality_inspection_template,
			};
		};
	},

	setup_corrective_job_card(frm) {
		frm.add_custom_button(
			__("Corrective Job Card"),
			() => {
				const operations = frm.doc.sub_operations
					.map((d) => d.sub_operation)
					.concat(frm.doc.operation);

				const fields = [
					{
						fieldtype: "Link",
						label: __("Corrective Operation"),
						options: "Operation",
						fieldname: "operation",
						reqd: 1,
						get_query() {
							return { filters: { is_corrective_operation: 1 } };
						},
					},
					{
						fieldtype: "Link",
						label: __("For Operation"),
						options: "Operation",
						fieldname: "for_operation",
						reqd: 1,
						get_query() {
							return { filters: { name: ["in", operations] } };
						},
					},
				];

				frappe.prompt(
					fields,
					(d) => frm.events.make_corrective_job_card(frm, d.operation, d.for_operation),
					__("Select Corrective Operation"),
					__("Create")
				);
			},
			__("Create")
		);
	},

	make_corrective_job_card(frm, operation, for_operation) {
		frappe.call({
			method: "erpnext.manufacturing.doctype.job_card.mapper.make_corrective_job_card",
			args: {
				source_name: frm.doc.name,
				operation: operation,
				for_operation: for_operation,
			},
			callback(r) {
				if (r.message) {
					frappe.model.sync(r.message);
					frappe.set_route("Form", r.message.doctype, r.message.name);
				}
			},
		});
	},

	operation(frm) {
		if (frm.doc.operation_id) {
			frm.set_value("operation_id", "");
		}

		if (!frm.doc.operation || !frm.doc.work_order) return;

		const { operation, work_order } = frm.doc;
		const is_current = () => frm.doc.operation === operation && frm.doc.work_order === work_order;

		frappe.call({
			method: "erpnext.manufacturing.doctype.job_card.job_card.get_operation_details",
			type: "GET",
			args: { work_order, operation },
			callback(r) {
				if (!is_current() || !r.message || !r.message.length) return;

				if (r.message.length == 1) {
					frm.set_value("operation_id", r.message[0].name);
				} else {
					frappe.prompt(
						{
							fieldname: "operation_row",
							fieldtype: "Select",
							label: __("Operation Row"),
							options: r.message.map((row) => ({ label: row.idx, value: row.name })),
							reqd: 1,
							description: __("Operation {0} is added multiple times in the work order {1}", [
								operation,
								work_order,
							]),
						},
						(values) => {
							if (is_current()) {
								frm.set_value("operation_id", values.operation_row);
							}
						},
						__("Select Operation Row")
					);
				}
			},
		});
	},

	make_time_log(frm, args) {
		frm.events.update_sub_operation(frm, args);

		frappe.call({
			method: "erpnext.manufacturing.doctype.job_card.job_card.make_time_log",
			args: { args },
			freeze: true,
			callback() {
				frm.reload_doc();
				frm.trigger("make_dashboard");
			},
		});
	},

	update_sub_operation(frm, args) {
		if (frm.doc.sub_operations?.length) {
			const pending_sub_ops = frm.doc.sub_operations.filter((d) => d.status != "Complete");
			if (pending_sub_ops.length) {
				args["sub_operation"] = pending_sub_ops[0].sub_operation;
			}
		}
	},

	make_dashboard(frm, has_items) {
		if (frm.doc.__islocal) return false;

		frm.dashboard.refresh();

		// Clear any previously running timer tick before re-rendering.
		if (frm._jcd_timer_interval) {
			clearInterval(frm._jcd_timer_interval);
			frm._jcd_timer_interval = null;
		}

		const wrapper = $(frm.fields_dict["job_card_dashboard"].wrapper);
		wrapper.empty();

		if (frm.doc.docstatus !== 0) {
			return;
		}

		const { doc } = frm;
		const { time_logs, status } = doc;

		// ── Determine which action buttons to show ────────────────────────
		const accounted_qty = flt(
			doc.total_completed_qty + doc.process_loss_qty,
			precision("for_quantity", doc)
		);
		const has_remaining_qty = doc.for_quantity > accounted_qty;
		const pending_transfer =
			has_items && doc.items.some((row) => flt(row.transferred_qty) < flt(row.required_qty));
		const materials_ready = doc.skip_material_transfer || doc.is_corrective_job_card || !pending_transfer;

		let last_row = {};
		const has_sub_ops_or_pending_qty = doc.sub_operations?.length || doc.pending_qty > 0;
		if (has_sub_ops_or_pending_qty && time_logs?.length) {
			last_row = get_last_row(time_logs);
		}

		const no_time_logs_yet = !time_logs?.length;
		const pending_qty_cycle_done = flt(doc.pending_qty) > 0.0 && last_row?.to_time;
		const sub_operation_cycle_done = doc.sub_operations?.length && last_row?.to_time;
		const should_show_start =
			(no_time_logs_yet || pending_qty_cycle_done || sub_operation_cycle_done) && !doc.is_paused;

		const last_log_complete = time_logs?.length && time_logs[time_logs.length - 1].to_time;
		const is_on_hold = status === "On Hold";
		const is_actively_running = !!(
			time_logs?.length &&
			!last_log_complete &&
			!is_on_hold &&
			!doc.is_paused
		);

		let show_start = false,
			show_pause = false,
			show_resume = false,
			show_complete = false,
			is_timer_running = false;

		if (has_remaining_qty && materials_ready) {
			const manufactured_qty = doc.manufactured_qty || doc.total_completed_qty;
			const qty_yet_to_manufacture = doc.for_quantity - (manufactured_qty + doc.process_loss_qty);

			if (should_show_start) {
				show_start = true;
			} else if (doc.is_paused) {
				show_resume = true;
			} else if (qty_yet_to_manufacture > 0) {
				show_pause = true;
				show_complete = true;
				is_timer_running = true;
			}
		}

		// ── Timer color reflects job state ────────────────────────────────
		const [timer_color, timer_bg, timer_border] = [
			"var(--gray-600,#6b7280)",
			"var(--gray-100,#f3f4f6)",
			"var(--gray-300,#d1d5db)",
		];

		// ── Action button HTML ────────────────────────────────────────────
		const btn = (cls, icon_path, label, icon_color) => `
			<button class="btn btn-sm ${cls}" style="display:inline-flex;align-items:center;gap:5px;font-weight:600;padding:6px 14px;">
				${frappe.utils.icon(icon_path, "sm", "", "", "", "", icon_color)}
				${label}
			</button>`;

		const icons = {
			play: { d: '<polygon points="5 3 19 12 5 21 5 3"/>', fill: "currentColor", stroke: "none" },
			pause: {
				d: '<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>',
				fill: "currentColor",
				stroke: "none",
			},
			check: { d: '<polyline points="20 6 9 17 4 12"/>', sw: 3 },
		};

		const show_move = has_remaining_qty && !materials_ready;

		const buttons_html = [
			show_move && btn("btn-primary jcd-btn-move", "truck", __("Move Materials")),
			show_start && btn("btn-primary jcd-btn-start", "play", __("Start Job")),
			show_resume && btn("btn-primary jcd-btn-resume", "play", __("Resume Job")),
			show_pause && btn("btn-default jcd-btn-pause", "pause", __("Pause Job")),
			show_complete && btn("btn-primary jcd-btn-complete", "check", __("Complete Job"), "white"),
		]
			.filter(Boolean)
			.join("");

		// ── Render widget ─────────────────────────────────────────────────
		wrapper.append(`
			<div class="job-card-dashboard-widget"
				style="border:1px solid var(--border-color);border-radius:var(--border-radius-lg,8px);
					background:var(--card-bg,#fff);padding:16px 20px;margin-bottom:16px;">
				${frm.events.get_job_steps_html(frm, has_items)}
				<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;">
					<div>
						<div style="font-size:10px;color:var(--text-muted);font-weight:600;
							text-transform:uppercase;letter-spacing:0.6px;margin-bottom:6px;">
							${__("Elapsed Time")}
						</div>
						<div style="display:flex;align-items:center;gap:8px;">
							${frappe.utils.icon("clock-4", "md", "", "", "", "", timer_color)}
							<span class="jcd-stopwatch"
								style="font-family:var(--monospace-font,'Courier New',monospace);
								font-size:28px;font-weight:700;letter-spacing:2px;color:${timer_color};">
								00:00:00
							</span>
						</div>
					</div>
					<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
						${buttons_html}
					</div>
				</div>
			</div>`);

		// ── Wire up button click handlers ─────────────────────────────────
		if (show_move) {
			wrapper.find(".jcd-btn-move").on("click", () => frm.events.move_materials(frm));
		}

		if (show_start) {
			wrapper.find(".jcd-btn-start").on("click", () => {
				const has_no_employee = !frm.doc.employee || !frm.doc.employee.length;

				if (has_no_employee) {
					// Capture the start time only when the employee dialog is submitted, not on click,
					// so the time spent selecting the operator is not counted as worked time.
					frappe.prompt(
						{
							fieldtype: "Table MultiSelect",
							label: __("Select Employees"),
							options: "Job Card Time Log",
							fieldname: "employees",
							reqd: 1,
							// a dialog field has no DocType, so name the field that allows ignoring user permissions
							get_query: () => ({
								reference_doctype: "Job Card",
								link_fieldname: "employee",
								filters: { status: "Active" },
							}),
						},
						(d) => frm.events.start_timer(frm, frappe.datetime.system_datetime(), d.employees),
						__("Assign Job to Employee")
					);
				} else {
					frm.events.start_timer(frm, frappe.datetime.system_datetime(), frm.doc.employee);
				}
			});
		}

		if (show_resume) {
			wrapper.find(".jcd-btn-resume").on("click", () => {
				frm.call({
					method: "resume_job",
					doc: frm.doc,
					args: { start_time: frappe.datetime.system_datetime() },
					callback() {
						frm.reload_doc();
					},
				});
			});
		}

		if (show_pause) {
			wrapper.find(".jcd-btn-pause").on("click", () => {
				frm.call({
					method: "pause_job",
					doc: frm.doc,
					args: { end_time: frappe.datetime.system_datetime() },
					callback() {
						frm.reload_doc();
					},
				});
			});
		}

		if (show_complete) {
			wrapper.find(".jcd-btn-complete").on("click", () => {
				frm.trigger("complete_job_card");
			});
		}

		// ── Timer tick ────────────────────────────────────────────────────
		const timer_el = wrapper.find(".jcd-stopwatch");
		const pad = (n) => String(n).padStart(2, "0");
		const update_stopwatch = (secs) => {
			const h = Math.floor(secs / 3600);
			const m = Math.floor((secs % 3600) / 60);
			const s = Math.floor(secs % 60);
			timer_el.text(`${pad(h)}:${pad(m)}:${pad(s)}`);
		};

		const tick = () => update_stopwatch(frm.events.get_current_time(frm));
		tick();

		if (is_actively_running) {
			frm._jcd_timer_interval = setInterval(tick, 1000);
		}

		// Demote Submit to btn-default when an action button is already primary.
		const has_action_button = show_start || show_resume || show_complete;
		if (frm.page.btn_primary) {
			frm.page.btn_primary
				.toggleClass("btn-primary", !has_action_button)
				.toggleClass("btn-default", has_action_button);
		}

		return is_timer_running;
	},

	get_current_time(frm) {
		// union of the intervals, so parallel operators count once; UTC gives wall-clock diffs, as on the server
		const now = frappe.datetime.system_datetime();
		const intervals = frm.doc.time_logs
			.filter((d) => d.from_time)
			.map((d) => [moment.utc(d.from_time), moment.utc(d.to_time || now)])
			.sort((a, b) => a[0] - b[0]);

		let current_time = 0;
		let current_start = null;
		let current_end = null;
		intervals.forEach(([start, end]) => {
			if (current_end && start <= current_end) {
				current_end = moment.max(current_end, end);
				return;
			}
			if (current_end) {
				current_time += current_end.diff(current_start, "seconds", true);
			}
			[current_start, current_end] = [start, end];
		});

		if (current_end) {
			current_time += current_end.diff(current_start, "seconds", true);
		}
		return current_time;
	},

	hide_timer(frm) {
		if (frm._jcd_timer_interval) {
			clearInterval(frm._jcd_timer_interval);
			frm._jcd_timer_interval = null;
		}
		$(frm.fields_dict["job_card_dashboard"].wrapper).empty();
	},

	for_quantity(frm) {
		if (frm.doc.is_corrective_job_card) {
			return;
		}

		frm.call({
			method: "get_required_items",
			doc: frm.doc,
			callback() {
				refresh_field("items");
			},
		});
	},

	make_material_request(frm, only_shortage = false) {
		frappe.model.open_mapped_doc({
			method: "erpnext.manufacturing.doctype.job_card.mapper.make_material_request",
			frm: frm,
			args: only_shortage === true ? { only_shortage: 1 } : null,
			run_link_triggers: true,
		});
	},

	make_stock_entry(frm) {
		frappe.model.open_mapped_doc({
			method: "erpnext.manufacturing.doctype.job_card.mapper.make_stock_entry",
			frm: frm,
			run_link_triggers: true,
		});
	},

	make_stock_return_entry(frm) {
		frappe.call({
			method: "erpnext.manufacturing.doctype.job_card.mapper.make_stock_return_entry",
			args: { job_card: frm.doc.name },
			callback(r) {
				if (r.exc) return;
				const doc = frappe.model.sync(r.message)[0];
				frappe.set_route("Form", doc.doctype, doc.name);
			},
		});
	},

	set_total_completed_qty(frm) {
		frm.doc.total_completed_qty = 0;
		frm.doc.time_logs.forEach((d) => {
			if (d.completed_qty) {
				frm.doc.total_completed_qty += d.completed_qty;
			}
		});

		if (frm.doc.total_completed_qty && frm.doc.for_quantity > frm.doc.total_completed_qty) {
			const flt_precision = precision("for_quantity", frm.doc);
			const process_loss_qty =
				flt(frm.doc.for_quantity, flt_precision) - flt(frm.doc.total_completed_qty, flt_precision);
			frm.set_value("process_loss_qty", process_loss_qty);
		}

		refresh_field("total_completed_qty");
	},

	source_warehouse(frm) {
		if (frm.doc.source_warehouse) {
			frm.doc.items.forEach((d) => {
				frappe.model.set_value(d.doctype, d.name, "source_warehouse", frm.doc.source_warehouse);
			});
		}
	},
});

frappe.ui.form.on("Job Card Time Log", {
	completed_qty(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.completed_qty) {
			frappe.model.set_value(row.doctype, row.name, {
				time_in_mins: 0,
				to_time: "",
			});
		}

		frm.events.set_total_completed_qty(frm);
	},
});

function get_last_completed_row(time_logs) {
	const completed_rows = time_logs.filter((d) => d.to_time);
	return completed_rows[completed_rows.length - 1];
}

function get_last_row(time_logs) {
	return time_logs[time_logs.length - 1] || {};
}

function can_overproduce(frm) {
	return flt(frm.doc.__onload?.overproduction_percentage) > 0;
}

function get_completable_qty(frm, qty) {
	const max_completable_qty = frm.doc.__onload?.max_completable_qty;
	if (max_completable_qty == null) {
		return qty;
	}

	return Math.min(flt(qty), Math.max(flt(max_completable_qty), 0));
}

function get_qty_with_uom(qty, stock_uom) {
	return stock_uom ? `${flt(qty)} ${stock_uom}` : flt(qty);
}
