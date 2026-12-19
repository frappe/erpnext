// Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Work Order", {
	setup: function (frm) {
		frm.custom_make_buttons = {
			"Stock Entry": "Start",
			"Pick List": "Pick List",
			"Job Card": "Create Job Card",
		};

		frm.ignore_doctypes_on_cancel_all = ["Serial and Batch Bundle"];

		// Set query for warehouses
		frm.events.set_company_filters(frm, "wip_warehouse");
		frm.events.set_company_filters(frm, "source_warehouse");
		frm.events.set_company_filters(frm, "fg_warehouse");
		frm.events.set_company_filters(frm, "scrap_warehouse");

		frm.set_query("source_warehouse", "required_items", function () {
			return {
				filters: {
					company: frm.doc.company,
				},
			};
		});

		frm.set_query("sales_order", function () {
			return {
				filters: {
					status: ["not in", ["Closed", "On Hold"]],
				},
			};
		});

		// Set query for BOM
		frm.set_query("bom_no", function () {
			if (frm.doc.production_item) {
				return {
					query: "erpnext.controllers.queries.bom",
					filters: { item: cstr(frm.doc.production_item) },
				};
			} else {
				frappe.msgprint(__("Please enter Production Item first"));
			}
		});

		// Set query for FG Item
		frm.set_query("production_item", function () {
			return {
				query: "erpnext.controllers.queries.item_query",
				filters: {
					is_stock_item: 1,
				},
			};
		});

		// Set query for FG Item
		frm.set_query("project", function () {
			return {
				filters: [["Project", "status", "not in", "Completed, Cancelled"]],
			};
		});

		frm.set_query("operation", "required_items", function () {
			return {
				query: "erpnext.manufacturing.doctype.work_order.work_order.get_bom_operations",
				filters: {
					parent: frm.doc.bom_no,
					parenttype: "BOM",
				},
			};
		});

		frm.set_query("sales_order", function () {
			if (frm.doc.production_item) {
				return {
					query: "erpnext.manufacturing.doctype.work_order.work_order.query_sales_order",
					filters: {
						production_item: frm.doc.production_item,
					},
				};
			}
		});

		// formatter for work order operation
		frm.set_indicator_formatter("operation", function (doc) {
			return doc.status === "Completed" ? "green" : "orange";
		});

		frm.fields_dict["non_stock_items"].grid.set_column_disp_in_list_view("secondary_item_type", false);
		frm.fields_dict["secondary_items"].grid.set_column_disp_in_list_view("rate", false);
	},

	set_company_filters(frm, fieldname) {
		frm.set_query(fieldname, () => {
			return {
				filters: {
					company: frm.doc.company,
				},
			};
		});
	},

	onload: function (frm) {
		if (!frm.doc.status) frm.doc.status = "Draft";

		frm.add_fetch("sales_order", "project", "project");

		if (frm.doc.__islocal) {
			frm.set_value({
				actual_start_date: "",
				actual_end_date: "",
			});
			erpnext.work_order.set_default_warehouse(frm);
		}

		if (frm.doc.docstatus == 0 && frm.doc.bom_no) {
			frappe.call({
				method: "erpnext.manufacturing.doctype.work_order.work_order.check_if_scrap_warehouse_mandatory",
				type: "GET",
				args: {
					bom_no: frm.doc.bom_no,
				},
				callback: function (r) {
					if (r.message["set_scrap_wh_mandatory"]) {
						frm.toggle_reqd("scrap_warehouse", true);
					}
				},
			});
		}
	},

	onload_post_render(frm) {
		const label = frm.doc.__onload?.secondary_items_generated
			? __("Secondary Items (as per Manufacture Entries)")
			: __("Secondary Items (as per BOM)");

		frm.set_df_property("secondary_items", "label", label);
		frm.fields_dict["secondary_items"].grid.wrapper?.find("> .control-label").text(label);
	},

	company: function (frm) {
		erpnext.work_order.set_default_warehouse(frm);
	},

	source_warehouse: function (frm) {
		let transaction_controller = new erpnext.TransactionController();
		transaction_controller.autofill_warehouse(
			frm.doc.required_items,
			"source_warehouse",
			frm.doc.source_warehouse
		);
	},

	allow_alternative_item: function (frm) {
		let has_alternative = false;
		if (frm.doc.required_items) {
			has_alternative = frm.doc.required_items.find((i) => i.allow_alternative_item === 1);
		}

		if (frm.doc.allow_alternative_item && frm.doc.docstatus === 0 && has_alternative) {
			frm.add_custom_button(__("Alternate Item"), () => {
				erpnext.utils.select_alternate_items({
					frm: frm,
					child_docname: "required_items",
					warehouse_field: "source_warehouse",
					available_qty_field: "available_qty_at_source_warehouse",
					child_doctype: "Work Order Item",
					original_item_field: "original_item",
					condition: (d) => {
						if (d.allow_alternative_item) {
							return true;
						}
					},
				});
			});
		} else {
			frm.remove_custom_button(__("Alternate Item"));
		}
	},

	refresh: function (frm) {
		erpnext.toggle_naming_series(frm);
		erpnext.work_order.set_custom_buttons(frm);
		frm.set_intro("");

		frm.toggle_enable("use_multi_level_bom", !frm.doc.track_semi_finished_goods);

		if (frm.doc.docstatus === 0 && !frm.is_new()) {
			frm.set_intro(__("Submit this Work Order for further processing."));
		} else {
			frm.trigger("show_progress_for_items");
			frm.trigger("show_progress_for_operations");
		}

		if (frm.doc.status != "Closed") {
			if (
				frm.doc.docstatus === 1 &&
				frm.doc.status !== "Completed" &&
				frm.doc.operations &&
				frm.doc.operations.length
			) {
				if (frm.doc.__onload?.show_create_job_card_button) {
					frm.add_custom_button(
						__("Create Job Card"),
						() => {
							frm.trigger("make_job_card");
						},
						__("Create")
					);
				}
			}
		}

		let pending_ops = frm.doc?.operations?.filter(
			(op) =>
				flt(flt(op.completed_qty) + flt(op.process_loss_qty), precision("completed_qty", op)) <
				erpnext.work_order.get_operation_target_qty(frm, op)
		);
		// Jump to the operator Shop Floor view, pre-filtered to this work order.
		if (
			frm.doc.docstatus === 1 &&
			frm.doc.status !== "Closed" &&
			!frm.doc.track_semi_finished_goods &&
			pending_ops?.length
		) {
			frm.add_custom_button(__("Operator Dashboard"), () => {
				frappe.route_options = { work_order: frm.doc.name };
				frappe.set_route("shop-floor");
			});
		}
		erpnext.work_order.add_start_button(frm);

		if (
			frm.doc.__onload?.is_process_manufacturing &&
			!frm.is_new() &&
			!["Cancelled", "Closed"].includes(frm.doc.status) &&
			frappe.boot.page_info?.["plant-builder"]
		) {
			frm.add_custom_button(__("Open in Plant Builder"), () => {
				frappe.set_route("plant-builder", "run", frm.doc.name);
			});
		}

		if (frm.doc.status == "Completed") {
			if (frm.doc.__onload.backflush_raw_materials_based_on == "Material Transferred for Manufacture") {
				frm.add_custom_button(
					__("BOM"),
					() => {
						frm.trigger("make_bom");
					},
					__("Create")
				);
			}
		}

		if (
			frm.doc.docstatus === 1 &&
			["Closed", "Completed"].includes(frm.doc.status) &&
			erpnext.work_order.get_disassemblable_qty(frm) > 0
		) {
			frm.add_custom_button(
				__("Disassemble Order"),
				() => {
					frm.trigger("make_disassembly_order");
				},
				__("Create")
			);
		}

		frm.trigger("add_custom_button_to_return_components");
		frm.trigger("add_change_finished_item_button");
		frm.trigger("allow_alternative_item");
		frm.trigger("hide_reserve_stock_button");
		frm.trigger("toggle_items_editable");
		frm.trigger("set_fg_warehouse_mandatory");
		frm.trigger("toggle_hide_fields");
		erpnext.work_order.render_linked_lists(frm);
	},

	on_tab_change(frm) {
		frm.wo_linked_lists && frm.wo_linked_lists.load_active_tab();
	},

	toggle_hide_fields(frm) {
		frm.toggle_display("operations", frm.doc?.operations && frm.doc.operations.length > 0);
	},

	skip_transfer(frm) {
		frm.trigger("set_fg_warehouse_mandatory");
	},

	toggle_items_editable(frm) {
		let allow_edit = true;
		if (!frm.doc.__onload?.allow_editing_items) allow_edit = false;

		frm.set_df_property("required_items", "cannot_delete_rows", !allow_edit);
		frm.set_df_property("required_items", "cannot_add_rows", !allow_edit);

		const grid = frm.fields_dict["required_items"].grid;
		grid.update_docfield_property("item_code", "read_only", !allow_edit);
		grid.update_docfield_property("required_qty", "read_only", !allow_edit);
		grid.refresh();
	},

	hide_reserve_stock_button(frm) {
		frm.toggle_display("reserve_stock", false);
		if (frm.doc.__onload?.enable_stock_reservation) {
			frm.toggle_display("reserve_stock", true);
		}
	},

	has_unreserved_stock(frm) {
		let has_unreserved_stock = frm.doc.required_items.some(
			(item) => erpnext.stock_reservation.get_work_order_unreserved_qty(item) > 0
		);

		return has_unreserved_stock;
	},

	has_reserved_stock(frm) {
		let has_reserved_stock = frm.doc.required_items.some((item) => flt(item.stock_reserved_qty) > 0);

		return has_reserved_stock;
	},

	set_fg_warehouse_mandatory(frm) {
		let mandatory = frm.doc.skip_transfer === 1 || frm.doc.track_semi_finished_goods === 1 ? false : true;
		frm.toggle_reqd("fg_warehouse", mandatory);
	},

	add_custom_button_to_return_components: function (frm) {
		if (frm.doc.docstatus === 1 && ["Closed", "Completed"].includes(frm.doc.status)) {
			// per item, since rows of one item split transfers by warehouse but consumption by required qty
			let pending_qty_by_item = {};
			frm.doc.required_items.forEach((d) => {
				// consumed_qty already includes returned_qty
				pending_qty_by_item[d.item_code] =
					flt(pending_qty_by_item[d.item_code]) + flt(d.transferred_qty) - flt(d.consumed_qty);
			});

			let has_pending_qty = Object.values(pending_qty_by_item).some(
				(qty) => flt(qty, precision("transferred_qty", frm.doc.required_items[0])) > 0
			);

			if (has_pending_qty) {
				frm.add_custom_button(__("Return Components"), function () {
					frm.trigger("create_stock_return_entry");
				});
			}
		}
	},

	add_change_finished_item_button: function (frm) {
		if (
			frm.doc.docstatus !== 1 ||
			["Stopped", "Closed"].includes(frm.doc.status) ||
			!frm.doc.__onload?.allow_alternative_finished_goods ||
			!frm.doc.__onload?.has_alternative_finished_goods ||
			!flt(frm.doc.produced_qty)
		) {
			return;
		}

		frm.add_custom_button(__("Change Finished Item"), () => {
			frm.trigger("change_finished_item");
		});
	},

	change_finished_item: function (frm) {
		frappe.call({
			method: "erpnext.manufacturing.doctype.work_order.mapper.get_fg_conversion_details",
			type: "GET",
			args: { work_order: frm.doc.name },
			callback: function (r) {
				if (!r.message.alternative_items.length) {
					frappe.msgprint(
						__(
							"Please create Item Alternative records for the item {0} to change the finished item.",
							[frappe.utils.get_form_link("Item", frm.doc.production_item, true)]
						)
					);
					return;
				}

				if (!flt(r.message.available_qty)) {
					frappe.msgprint(
						__(
							"The produced qty of the item {0} has already been converted or disassembled in full.",
							[frm.doc.production_item.bold()]
						)
					);
					return;
				}

				frm.events.show_change_finished_item_dialog(frm, r.message);
			},
		});
	},

	show_change_finished_item_dialog: function (frm, { alternative_items, available_qty }) {
		const dialog = new frappe.ui.Dialog({
			title: __("Change Finished Item"),
			fields: [
				{
					fieldtype: "Link",
					fieldname: "item_code",
					label: __("Actual Finished Item"),
					options: "Item",
					reqd: 1,
					default: alternative_items.length === 1 ? alternative_items[0] : undefined,
					get_query: () => {
						return { filters: { name: ["in", alternative_items] } };
					},
				},
				{
					fieldtype: "Float",
					fieldname: "qty",
					label: __("Qty to Convert"),
					reqd: 1,
					default: available_qty,
					description: __("Available produced qty of the item {0} is {1}.", [
						frm.doc.production_item.bold(),
						cstr(available_qty).bold(),
					]),
				},
			],
			primary_action_label: __("Create Stock Entry"),
			primary_action: (values) => {
				dialog.hide();
				frappe.call({
					method: "erpnext.manufacturing.doctype.work_order.mapper.make_fg_conversion_entry",
					args: {
						work_order: frm.doc.name,
						item_code: values.item_code,
						qty: values.qty,
					},
					callback: function (r) {
						if (!r.exc) {
							let doc = frappe.model.sync(r.message);
							frappe.set_route("Form", doc[0].doctype, doc[0].name);
						}
					},
				});
			},
		});

		dialog.show();
	},

	create_stock_return_entry: function (frm) {
		frappe.call({
			method: "erpnext.manufacturing.doctype.work_order.mapper.make_stock_return_entry",
			args: {
				work_order: frm.doc.name,
			},
			callback: function (r) {
				if (!r.exc) {
					let doc = frappe.model.sync(r.message);
					frappe.set_route("Form", doc[0].doctype, doc[0].name);
				}
			},
		});
	},

	make_job_card: function (frm) {
		let qty = 0;
		let operations_data = [];

		const dialog = frappe.prompt(
			{
				fieldname: "operations",
				fieldtype: "Table",
				label: __("Operations"),
				cannot_add_rows: 1,
				cannot_delete_rows: 1,
				fields: [
					{
						fieldtype: "Link",
						fieldname: "operation",
						label: __("Operation"),
						read_only: 1,
						in_list_view: 1,
					},
					{
						fieldtype: "Link",
						fieldname: "workstation",
						label: __("Workstation"),
						read_only: 1,
						in_list_view: 1,
					},
					{
						fieldtype: "Data",
						fieldname: "name",
						label: __("Operation ID"),
					},
					{
						fieldtype: "Float",
						fieldname: "pending_qty",
						label: __("Pending Qty"),
					},
					{
						fieldtype: "Float",
						fieldname: "qty",
						label: __("Quantity to Manufacture"),
						read_only: 0,
						in_list_view: 1,
					},
					{
						fieldtype: "Float",
						fieldname: "batch_size",
						label: __("Batch Size"),
						read_only: 1,
					},
					{
						fieldtype: "Int",
						fieldname: "sequence_id",
						label: __("Sequence Id"),
						read_only: 1,
					},
					{
						fieldtype: "Check",
						fieldname: "skip_material_transfer",
						label: __("Skip Material Transfer"),
						read_only: 1,
					},
					{
						fieldtype: "Check",
						fieldname: "backflush_from_wip_warehouse",
						label: __("Backflush Materials From WIP Warehouse"),
						read_only: 1,
					},
				],
				data: operations_data,
				in_place_edit: true,
				get_data: function () {
					return operations_data;
				},
			},
			function () {
				const selected_rows = dialog.fields_dict["operations"].grid.get_selected_children();
				if (selected_rows.length == 0) {
					frappe.msgprint(__("Please select at least one operation to create Job Card"));
					return;
				}
				frappe.call({
					method: "erpnext.manufacturing.doctype.work_order.work_order.make_job_card",
					freeze: true,
					args: {
						work_order: frm.doc.name,
						operations: selected_rows,
						parent_bom: frm.doc.bom_no,
					},
					callback: function () {
						frm.reload_doc();
					},
				});
			},
			__("Job Card"),
			__("Create")
		);

		dialog.fields_dict["operations"].grid.grid_buttons.hide();

		var pending_qty = 0;
		frm.doc.operations.forEach((data) => {
			let operation_qty = erpnext.work_order.get_operation_target_qty(frm, data);
			if (data.completed_qty + data.process_loss_qty != operation_qty) {
				pending_qty = flt(
					operation_qty - flt(data.completed_qty) - flt(data.process_loss_qty),
					precision("completed_qty", data)
				);

				if (pending_qty > 0) {
					dialog.fields_dict.operations.df.data.push({
						__checked: 1,
						name: data.name,
						operation: data.operation,
						workstation: data.workstation,
						batch_size: data.batch_size,
						qty: pending_qty,
						pending_qty: pending_qty,
						sequence_id: data.sequence_id,
						skip_material_transfer: data.skip_material_transfer,
						backflush_from_wip_warehouse: data.backflush_from_wip_warehouse,
						time_in_mins: data.time_in_mins,
					});
				}
			}
		});
		dialog.fields_dict.operations.grid.refresh();
	},

	make_bom: function (frm) {
		frappe.call({
			method: "make_bom",
			doc: frm.doc,
			callback: function (r) {
				if (r.message) {
					var doc = frappe.model.sync(r.message)[0];
					frappe.set_route("Form", doc.doctype, doc.name);
				}
			},
		});
	},

	make_disassembly_order(frm) {
		erpnext.work_order
			.show_disassembly_prompt(frm)
			.then((data) => {
				if (flt(data.qty) <= 0) {
					frappe.msgprint(__("Disassemble Qty cannot be less than or equal to <b>0</b>."));
					return;
				}
				return frappe.xcall("erpnext.manufacturing.doctype.work_order.mapper.make_stock_entry", {
					work_order_id: frm.doc.name,
					purpose: "Disassemble",
					qty: data.qty,
					source_stock_entry: data.source_stock_entry,
				});
			})
			.then((stock_entry) => {
				if (stock_entry) {
					frappe.model.sync(stock_entry);
					frappe.set_route("Form", stock_entry.doctype, stock_entry.name);
				}
			});
	},

	show_progress_for_items: function (frm) {
		var bars = [];
		var message = "";
		var added_min = false;

		// produced qty
		let produced_qty = flt(frm.doc.produced_qty) - flt(frm.doc.disassembled_qty);
		var title = __("{0} items produced", [produced_qty]);
		bars.push({
			title: title,
			width: (flt(produced_qty) / frm.doc.qty) * 100 + "%",
			progress_class: "progress-bar-success",
		});
		if (bars[0].width == "0%") {
			bars[0].width = "0.5%";
			added_min = 0.5;
		}
		message = title;
		// pending qty
		if (!frm.doc.skip_transfer) {
			var pending_complete =
				frm.doc.material_transferred_for_manufacturing -
				frm.doc.produced_qty -
				frm.doc.process_loss_qty;
			if (pending_complete > 0) {
				var width = (pending_complete / frm.doc.qty) * 100 - added_min;
				title = __("{0} items in progress", [pending_complete]);
				let progress_class = "progress-bar-warning";
				if (frm.doc.status == "Closed") {
					if (frm.doc.required_items.find((d) => d.returned_qty > 0)) {
						title = __("{0} items returned", [pending_complete]);
						progress_class = "progress-bar-warning";
					} else {
						title = __("{0} items to return", [pending_complete]);
						progress_class = "progress-bar-info";
					}
				}

				bars.push({
					title: title,
					width: (width > 100 ? "99.5" : width) + "%",
					progress_class: progress_class,
				});
				message = message + ". " + title;
			}
		}

		//process loss qty
		if (frm.doc.process_loss_qty) {
			var process_loss_width = (frm.doc.process_loss_qty / frm.doc.qty) * 100;
			title = __("{0} items lost during process.", [frm.doc.process_loss_qty]);
			bars.push({
				title: title,
				width: process_loss_width + "%",
				progress_class: "progress-bar-danger",
			});
			message = message + ". " + title;
		}

		// disassembled qty
		if (frm.doc.disassembled_qty) {
			var disassembled_width = (frm.doc.disassembled_qty / frm.doc.qty) * 100;
			title = __("{0} items disassembled", [frm.doc.disassembled_qty]);
			bars.push({
				title: title,
				width: disassembled_width + "%",
				progress_class: "progress-bar-secondary",
			});
			message = message + ". " + title;
		}

		frm.dashboard.add_progress(__("Status"), bars, message);
	},

	show_progress_for_operations: function (frm) {
		if (frm.doc.operations && frm.doc.operations.length) {
			let progress_class = {
				"Work in Progress": "progress-bar-warning",
				Completed: "progress-bar-success",
			};

			let bars = [];
			let message = "";
			let title = "";
			let status_wise_oprtation_data = {};
			let total_completed_qty = frm.doc.qty * frm.doc.operations.length;

			frm.doc.operations.forEach((d) => {
				let operation_qty = erpnext.work_order.get_operation_target_qty(frm, d);
				let completed_qty = operation_qty
					? Math.min((flt(d.completed_qty) + flt(d.process_loss_qty)) / operation_qty, 1) *
					  frm.doc.qty
					: frm.doc.qty;
				if (!status_wise_oprtation_data[d.status]) {
					status_wise_oprtation_data[d.status] = [completed_qty, d.operation];
				} else {
					status_wise_oprtation_data[d.status][0] += completed_qty;
					status_wise_oprtation_data[d.status][1] += ", " + d.operation;
				}
			});

			for (let key in status_wise_oprtation_data) {
				title = __("{0} Operations: {1}", [__(key), status_wise_oprtation_data[key][1].bold()]);
				bars.push({
					title: title,
					width: (status_wise_oprtation_data[key][0] / total_completed_qty) * 100 + "%",
					progress_class: progress_class[key],
				});

				message += title + ". ";
			}

			frm.dashboard.add_progress(__("Status"), bars, message);
		}
	},

	production_item: function (frm) {
		if (frm.doc.production_item) {
			frappe.call({
				method: "erpnext.manufacturing.doctype.work_order.work_order.get_item_details",
				type: "QUERY",
				args: {
					item: frm.doc.production_item,
					project: frm.doc.project,
				},
				freeze: true,
				callback: function (r) {
					if (r.message) {
						frm.set_value("sales_order", "");
						erpnext.in_production_item_onchange = true;

						$.each(
							[
								"description",
								"stock_uom",
								"project",
								"bom_no",
								"allow_alternative_item",
								"transfer_material_against",
								"item_name",
							],
							function (i, field) {
								frm.set_value(field, r.message[field]);
							}
						);

						if (r.message["set_scrap_wh_mandatory"]) {
							frm.toggle_reqd("scrap_warehouse", true);
						}
						erpnext.in_production_item_onchange = false;
					}
				},
			});
		}
	},

	project: function (frm) {
		if (!erpnext.in_production_item_onchange && !frm.doc.bom_no) {
			frm.trigger("production_item");
		}
	},

	bom_no: function (frm) {
		// a new BOM brings its own default source warehouse
		if (!frm.doc.subcontracting_inward_order) {
			frm.doc.source_warehouse = "";
		}
		frm.trigger("get_items_and_operations_from_bom");
	},

	get_items_and_operations_from_bom: function (frm) {
		return frm.call({
			doc: frm.doc,
			method: "get_items_and_operations_from_bom",
			freeze: true,
			callback: function (r) {
				if (r.message["set_scrap_wh_mandatory"]) {
					frm.toggle_reqd("scrap_warehouse", true);
				}

				frm.trigger("toggle_hide_fields");
			},
		});
	},

	use_multi_level_bom: function (frm) {
		if (frm.doc.bom_no) {
			frm.trigger("get_items_and_operations_from_bom");
		}
	},

	qty: function (frm) {
		frm.trigger("get_items_and_operations_from_bom");
	},

	before_submit: function (frm) {
		frm.fields_dict.required_items.grid.toggle_reqd("source_warehouse", true);
		frm.toggle_reqd("transfer_material_against", frm.doc.operations && frm.doc.operations.length > 0);
	},

	additional_operating_cost: function (frm) {
		erpnext.work_order.calculate_cost(frm.doc);
		erpnext.work_order.calculate_total_cost(frm);
	},

	on_submit() {
		frappe.route_hooks.after_submit = (frm) => {
			frm.reload_doc();
		};
	},
});

frappe.ui.form.on("Work Order Item", {
	allow_alternative_item(frm) {
		frm.trigger("allow_alternative_item");
	},
	source_warehouse: function (frm, cdt, cdn) {
		var row = locals[cdt][cdn];
		if (!row.item_code) {
			frappe.throw(__("Please set the Item Code first"));
		} else if (row.source_warehouse) {
			frappe.call({
				method: "erpnext.stock.utils.get_latest_stock_qty",
				type: "GET",
				args: {
					item_code: row.item_code,
					warehouse: row.source_warehouse,
				},
				callback: function (r) {
					frappe.model.set_value(
						row.doctype,
						row.name,
						"available_qty_at_source_warehouse",
						r.message
					);
				},
			});
		}
	},

	item_code: function (frm, cdt, cdn) {
		let row = locals[cdt][cdn];

		if (row.item_code) {
			frappe.call({
				method: "erpnext.stock.doctype.item.item.get_item_details",
				type: "GET",
				args: {
					item_code: row.item_code,
					company: frm.doc.company,
				},
				callback: function (r) {
					if (r.message) {
						frappe.model.set_value(cdt, cdn, {
							required_qty: row.required_qty || 1,
							item_name: r.message.item_name,
							description: r.message.description,
							source_warehouse:
								r.message.is_customer_provided_item &&
								frm.doc.subcontracting_inward_order_item
									? frm.doc.source_warehouse
									: r.message.default_warehouse,
							allow_alternative_item: r.message.allow_alternative_item,
							include_item_in_manufacturing: r.message.include_item_in_manufacturing,
						});
						// warehouse may be unchanged, so its qty is not refreshed by set_value
						frm.script_manager.trigger("source_warehouse", cdt, cdn);
						frm.refresh_field("required_items");
					}
				},
			});
		}
	},
});

frappe.ui.form.on("Work Order Operation", {
	workstation: function (frm, cdt, cdn) {
		var d = locals[cdt][cdn];
		if (d.workstation) {
			return frappe.db.get_doc("Workstation", d.workstation).then((doc) => {
				frappe.model.set_value(d.doctype, d.name, "hour_rate", doc.hour_rate);
				erpnext.work_order.calculate_cost(frm.doc);
				erpnext.work_order.calculate_total_cost(frm);
			});
		}
	},
	time_in_mins: function (frm, cdt, cdn) {
		erpnext.work_order.calculate_cost(frm.doc);
		erpnext.work_order.calculate_total_cost(frm);
	},
});

erpnext.work_order = {
	get_operation_qty(frm, row) {
		if (frm.doc.track_semi_finished_goods && flt(row.output_qty)) {
			return flt(row.output_qty);
		}

		return flt(frm.doc.qty);
	},

	get_operation_target_qty(frm, row) {
		return flt(frm.doc.__onload?.operation_target_qty?.[row.name] ?? this.get_operation_qty(frm, row));
	},

	set_custom_buttons: function (frm) {
		var doc = frm.doc;
		frm.has_start_btn = false;

		if (doc.docstatus === 1 && !["Closed", "Completed"].includes(doc.status)) {
			frm.add_custom_button(
				__("Close"),
				function () {
					frappe.confirm(__("Once the Work Order is Closed, it cannot be resumed."), () => {
						erpnext.work_order.change_work_order_status(frm, "Closed");
					});
				},
				__("Status")
			);
			if (doc.status != "Stopped" && doc.status != "Completed") {
				frm.add_custom_button(
					__("Stop"),
					function () {
						erpnext.work_order.change_work_order_status(frm, "Stopped");
					},
					__("Status")
				);
			} else if (doc.status == "Stopped") {
				frm.add_custom_button(
					__("Re-open"),
					function () {
						erpnext.work_order.change_work_order_status(frm, "Resumed");
					},
					__("Status")
				);
			}

			if (!frm.doc.track_semi_finished_goods) {
				const show_start_btn =
					frm.doc.skip_transfer || frm.doc.transfer_material_against == "Job Card" ? 0 : 1;

				if (show_start_btn) {
					const target_ratio = erpnext.work_order.get_target_qty(frm) / flt(frm.doc.qty);
					let pending_to_transfer = frm.doc.required_items.some(
						(item) => flt(item.transferred_qty) < flt(item.required_qty) * target_ratio
					);

					let transfer_extra_materials_percentage =
						frm.doc.__onload?.transfer_extra_materials_percentage;
					let allowed_qty = 0;
					let transfer_extra_materials = false;
					if (!pending_to_transfer && transfer_extra_materials_percentage) {
						allowed_qty =
							erpnext.work_order.get_target_qty(frm) +
							(transfer_extra_materials_percentage / 100) * frm.doc.qty;

						if (allowed_qty > frm.doc.material_transferred_for_manufacturing) {
							transfer_extra_materials = true;
						}
					}

					if (pending_to_transfer && frm.doc.status != "Stopped") {
						frm.has_start_btn = true;
						frm.add_custom_button(
							__("Pick List"),
							function () {
								erpnext.work_order.create_pick_list(frm);
							},
							__("Create")
						);

						frm.add_custom_button(
							__("Material Request"),
							function () {
								erpnext.work_order.make_material_request(frm);
							},
							__("Create")
						);
					} else if (transfer_extra_materials && allowed_qty) {
						let qty =
							allowed_qty -
							flt(
								flt(frm.doc.material_transferred_for_manufacturing) +
									flt(frm.doc.additional_transferred_qty)
							);

						if (qty > 0) {
							frm.add_custom_button(
								__("Additional Material Transfer"),
								function () {
									let purpose = "Material Transfer for Manufacture";
									erpnext.work_order
										.show_prompt_for_qty_input(frm, purpose, {
											qty: qty,
											additional_transfer_entry: 1,
										})
										.then((data) => {
											return frappe.xcall(
												"erpnext.manufacturing.doctype.work_order.mapper.make_stock_entry",
												{
													work_order_id: frm.doc.name,
													purpose: purpose,
													qty: data.qty,
													is_additional_transfer_entry: 1,
												}
											);
										})
										.then((stock_entry) => {
											frappe.model.sync(stock_entry);
											frappe.set_route("Form", stock_entry.doctype, stock_entry.name);
										});
								},
								__("Create")
							);
						}
					}
				}
			}

			if (frm.doc.status != "Stopped" && !frm.doc.track_semi_finished_goods) {
				// If "Material Consumption is check in Manufacturing Settings, allow Material Consumption
				if (frm.doc.__onload && frm.doc.__onload.material_consumption == 1) {
					if (flt(doc.material_transferred_for_manufacturing) > 0 || frm.doc.skip_transfer) {
						// Only show "Material Consumption" when required_qty > consumed_qty
						var counter = 0;
						var tbl = frm.doc.required_items || [];
						var tbl_lenght = tbl.length;
						for (var i = 0, len = tbl_lenght; i < len; i++) {
							let wo_item_qty =
								frm.doc.required_items[i].transferred_qty ||
								frm.doc.required_items[i].required_qty;
							if (flt(wo_item_qty) > flt(frm.doc.required_items[i].consumed_qty)) {
								counter += 1;
							}
						}
						if (counter > 0) {
							frm.add_custom_button(
								__("Material Consumption"),
								function () {
									erpnext.work_order.make_consumption_se(frm);
								},
								__("Create")
							);
						}
					}
				}

				if (!frm.doc.skip_transfer) {
					if (flt(doc.material_transferred_for_manufacturing) > 0) {
						const remaining_qty = flt(
							flt(doc.material_transferred_for_manufacturing) -
								flt(doc.produced_qty) -
								flt(doc.process_loss_qty),
							precision("qty")
						);
						if (remaining_qty > 0) {
							frm.add_custom_button(
								__("Finish"),
								function () {
									erpnext.work_order.make_se(frm, "Manufacture");
								},
								null,
								doc.material_transferred_for_manufacturing >= doc.qty ? "primary" : "default"
							);
						} else if (frm.doc.__onload && frm.doc.__onload.overproduction_percentage) {
							let allowance_percentage = frm.doc.__onload.overproduction_percentage;

							if (allowance_percentage > 0) {
								let allowed_qty = frm.doc.qty + (allowance_percentage / 100) * frm.doc.qty;

								if (flt(doc.produced_qty) < allowed_qty) {
									frm.add_custom_button(__("Finish"), function () {
										erpnext.work_order.make_se(frm, "Manufacture");
									});
								}
							}
						}
					}
				} else {
					if (flt(doc.produced_qty) < flt(doc.qty)) {
						frm.add_custom_button(
							__("Finish"),
							function () {
								erpnext.work_order.make_se(frm, "Manufacture");
							},
							null,
							"primary"
						);
					}
				}
			}
		}

		erpnext.work_order.setup_stock_reservation(frm);
	},

	add_start_button(frm) {
		if (!frm.has_start_btn) {
			return;
		}

		frm.add_custom_button(
			__("Start"),
			() => {
				erpnext.work_order.make_se(frm, "Material Transfer for Manufacture");
			},
			null,
			"primary"
		);
	},

	setup_stock_reservation(frm) {
		if (frm.doc.docstatus === 1 && frm.doc.reserve_stock) {
			if (
				!["Closed", "Completed"].includes(frm.doc.status) &&
				frm.events.has_unreserved_stock(frm) &&
				(frm.doc.skip_transfer || frm.doc.material_transferred_for_manufacturing < frm.doc.qty)
			) {
				frm.add_custom_button(
					__("Reserve"),
					() => erpnext.stock_reservation.make_entries(frm, "required_items"),
					__("Stock Reservation")
				);
			}

			if (frm.events.has_reserved_stock(frm)) {
				frm.add_custom_button(
					__("Unreserve"),
					() => erpnext.stock_reservation.unreserve_stock(frm),
					__("Stock Reservation")
				);

				frm.add_custom_button(
					__("Reserved Stock"),
					() => erpnext.stock_reservation.show_reserved_stock(frm, "required_items"),
					__("Stock Reservation")
				);
			}
		}
	},

	calculate_cost: function (doc) {
		if (doc.operations) {
			var op = doc.operations;
			doc.planned_operating_cost = 0.0;
			for (var i = 0; i < op.length; i++) {
				var planned_operating_cost = flt((flt(op[i].hour_rate) * flt(op[i].time_in_mins)) / 60, 2);
				frappe.model.set_value(
					"Work Order Operation",
					op[i].name,
					"planned_operating_cost",
					planned_operating_cost
				);
				doc.planned_operating_cost += planned_operating_cost;
			}
			refresh_field("planned_operating_cost");
		}
	},

	calculate_total_cost: function (frm) {
		let variable_cost = flt(frm.doc.actual_operating_cost) || flt(frm.doc.planned_operating_cost);
		frm.set_value("total_operating_cost", flt(frm.doc.additional_operating_cost) + variable_cost);
	},

	set_default_warehouse: function (frm) {
		if (frm.doc.company && !frm.doc.wip_warehouse) {
			let company = frm.doc.company;
			frappe.call({
				method: "erpnext.manufacturing.doctype.work_order.work_order.get_default_warehouse",
				type: "GET",
				args: {
					company: company,
				},
				callback: function (r) {
					// ignore stale responses if the company changed while the request was in flight
					if (!r.exe && frm.doc.company === company) {
						frm.set_value("wip_warehouse", r.message.wip_warehouse);
						frm.set_value("scrap_warehouse", r.message.scrap_warehouse);
					}
				},
			});
		}
	},

	get_max_transferable_qty: (frm, purpose) => {
		let max = 0;
		if (purpose === "Disassemble") {
			return erpnext.work_order.get_disassemblable_qty(frm);
		}

		const target_qty = erpnext.work_order.get_target_qty(frm);
		if (frm.doc.skip_transfer) {
			max = target_qty - flt(frm.doc.produced_qty);
		} else {
			if (purpose === "Manufacture") {
				max = flt(frm.doc.material_transferred_for_manufacturing) - flt(frm.doc.produced_qty);
			} else {
				max = target_qty - flt(frm.doc.material_transferred_for_manufacturing);
			}
		}
		return flt(max, precision("qty"));
	},

	get_target_qty: (frm) => {
		const lost_qty_to_make =
			frm.doc.complete_work_order_based_on === "Manufactured Qty" ? flt(frm.doc.process_loss_qty) : 0;
		return flt(frm.doc.qty) + lost_qty_to_make;
	},

	get_pending_operation_process_loss: (frm) => {
		if (!(frm.doc.operations || []).length) {
			return 0;
		}

		const total_loss = flt(frm.doc.__onload?.upstream_process_loss);
		return flt(Math.max(total_loss - flt(frm.doc.process_loss_qty), 0), precision("qty"));
	},

	get_max_requestable_qty: (frm) => {
		const target_ratio = erpnext.work_order.get_target_qty(frm) / flt(frm.doc.qty);
		const required = {};
		const covered = {};
		(frm.doc.required_items || []).forEach((row) => {
			required[row.item_code] = (required[row.item_code] || 0) + flt(row.required_qty);
			if (!(row.item_code in covered)) {
				covered[row.item_code] = flt(row.requested_qty) + flt(row.picked_qty);
			}
			covered[row.item_code] += flt(row.transferred_qty);
		});

		let max_fraction = 0;
		Object.keys(required).forEach((item_code) => {
			if (required[item_code] <= 0) return;
			const pending = required[item_code] * target_ratio - covered[item_code];
			max_fraction = Math.max(max_fraction, pending / required[item_code]);
		});
		// round up, so a pending qty below the qty precision is still requestable;
		// the server caps each item at its pending qty
		const factor = Math.pow(10, precision("qty"));
		return flt(Math.ceil(flt(max_fraction * flt(frm.doc.qty) * factor, 9)) / factor, precision("qty"));
	},

	get_disassemblable_qty: (frm) => {
		// produced qty not yet disassembled or converted to an alternative item
		return flt(
			frm.doc.produced_qty - frm.doc.disassembled_qty - flt(frm.doc.__onload?.converted_fg_qty),
			precision("qty")
		);
	},

	show_disassembly_prompt: function (frm) {
		let max_qty = this.get_disassemblable_qty(frm);

		let fields = [
			{
				fieldtype: "Link",
				label: __("Source Manufacture Entry"),
				fieldname: "source_stock_entry",
				options: "Stock Entry",
				description: __("Optional. Select a specific manufacture entry to reverse."),
				get_query: () => {
					return {
						filters: {
							work_order: frm.doc.name,
							purpose: "Manufacture",
							docstatus: 1,
						},
					};
				},
				onchange: async function () {
					if (!frm.disassembly_prompt) return;

					let se_name = this.value;
					let qty = max_qty;
					if (se_name) {
						const source_qty = await frappe.xcall(
							"erpnext.manufacturing.doctype.work_order.work_order.get_disassembly_available_qty",
							{ stock_entry_name: se_name },
							"GET"
						);
						qty = Math.min(max_qty, source_qty);
					}

					frm.disassembly_prompt.set_value("qty", qty);
					frm.disassembly_prompt.fields_dict.qty.set_description(__("Max: {0}", [qty]));
				},
			},
			{
				fieldtype: "Float",
				label: __("Qty for {0}", [__("Disassemble")]),
				fieldname: "qty",
				description: __("Max: {0}", [max_qty]),
				default: max_qty,
			},
		];

		return new Promise((resolve, reject) => {
			frm.disassembly_prompt = frappe.prompt(
				fields,
				(data) => resolve(data),
				__("Disassemble"),
				__("Create")
			);
		});
	},

	get_allowance_percentage: (frm, purpose) => {
		// same as the server: transfers use Transfer Extra %, falling back to Overproduction %
		const overproduction = flt(frm.doc.__onload?.overproduction_percentage);
		if (purpose === "Material Transfer for Manufacture") {
			return flt(frm.doc.__onload?.transfer_extra_materials_percentage) || overproduction;
		}
		return overproduction;
	},

	show_prompt_for_qty_input: function (frm, purpose, { qty, additional_transfer_entry, target } = {}) {
		let max = qty == null ? this.get_max_transferable_qty(frm, purpose) : qty;
		if (purpose === "Manufacture") {
			max = flt(Math.max(max - flt(frm.doc.process_loss_qty), 0), precision("qty"));
		}
		// a passed qty is already the caller's cap
		const allowance =
			qty == null ? (flt(frm.doc.qty) * this.get_allowance_percentage(frm, purpose)) / 100 : 0;
		const allowed_qty = flt(max + allowance, precision("qty"));
		// only the allowance may be left
		const default_qty = max || allowed_qty;
		const pending_process_loss =
			purpose === "Manufacture" ? this.get_pending_operation_process_loss(frm) : 0;

		let fields = [
			{
				fieldtype: "Float",
				label: __("Qty for {0}", [target || __(purpose)]),
				fieldname: "qty",
				description: __("Max: {0}", [allowed_qty]),
				default: default_qty,
				onchange: function () {
					if (pending_process_loss && frm.qty_prompt) {
						frm.qty_prompt.set_value(
							"finished_good_qty",
							flt(Math.max(flt(this.value) - pending_process_loss, 0), precision("qty"))
						);
					}
				},
			},
		];

		if (pending_process_loss) {
			fields.push(
				{
					fieldtype: "Float",
					label: __("Process Loss Qty"),
					fieldname: "process_loss_qty",
					default: pending_process_loss,
					read_only: 1,
					description: __("Process loss booked against the operations of this work order."),
				},
				{
					fieldtype: "Float",
					label: __("Finished Good Qty"),
					fieldname: "finished_good_qty",
					default: flt(Math.max(default_qty - pending_process_loss, 0), precision("qty")),
					read_only: 1,
					description: __("Actual quantity of the finished good that will be manufactured."),
				}
			);
		}

		return new Promise((resolve, reject) => {
			frm.qty_prompt = frappe.prompt(
				fields,
				(data) => {
					if (!data.qty || data.qty <= 0) {
						frappe.msgprint(__("Quantity must be greater than zero."));
						reject();
						return;
					}
					if (data.qty > allowed_qty) {
						frappe.msgprint(__("Quantity must not be more than {0}", [allowed_qty]));
						reject();
						return;
					}
					if (
						pending_process_loss &&
						flt(flt(data.qty) - pending_process_loss, precision("qty")) <= 0
					) {
						frappe.msgprint(
							__(
								"Qty for Manufacture must be greater than the process loss of {0} to produce a finished good.",
								[pending_process_loss]
							)
						);
						reject();
						return;
					}
					data.purpose = purpose;
					resolve(data);
				},
				__("Select Quantity"),
				__("Create")
			);
		});
	},

	make_se: function (frm, purpose, qty, is_additional_transfer_entry) {
		const only_leftover_items_pending =
			purpose === "Material Transfer for Manufacture" &&
			this.get_max_transferable_qty(frm, purpose) <= 0;

		if (qty || only_leftover_items_pending) {
			frappe
				.xcall("erpnext.manufacturing.doctype.work_order.mapper.make_stock_entry", {
					work_order_id: frm.doc.name,
					purpose: purpose,
					qty: qty || 0,
					is_additional_transfer_entry: is_additional_transfer_entry || 0,
				})
				.then((stock_entry) => {
					frappe.model.sync(stock_entry);
					frappe.set_route("Form", stock_entry.doctype, stock_entry.name);
				});
		} else {
			this.show_prompt_for_qty_input(frm, purpose)
				.then((data) => {
					return frappe.xcall("erpnext.manufacturing.doctype.work_order.mapper.make_stock_entry", {
						work_order_id: frm.doc.name,
						purpose: purpose,
						qty: data.qty,
					});
				})
				.then((stock_entry) => {
					frappe.model.sync(stock_entry);
					frappe.set_route("Form", stock_entry.doctype, stock_entry.name);
				});
		}
	},

	make_material_request: function (frm, purpose = "Material Transfer for Manufacture") {
		const max = this.get_max_requestable_qty(frm);
		if (max <= 0) {
			frappe.msgprint(__("All required items have already been transferred, requested or picked."));
			return;
		}

		const get_material_request = (for_qty) =>
			frappe.model.open_mapped_doc({
				method: "erpnext.manufacturing.doctype.work_order.mapper.make_material_request",
				frm,
				args: { for_qty: for_qty },
			});

		this.show_prompt_for_qty_input(frm, purpose, {
			qty: max,
			target: __("Material Request"),
		}).then((data) => get_material_request(data.qty));
	},

	create_pick_list: function (frm, purpose = "Material Transfer for Manufacture") {
		const max = this.get_max_requestable_qty(frm);
		if (max <= 0) {
			frappe.msgprint(__("All required items have already been transferred, requested or picked."));
			return;
		}

		const get_pick_list = (for_qty) =>
			frappe
				.xcall("erpnext.manufacturing.doctype.work_order.mapper.create_pick_list", {
					source_name: frm.doc.name,
					for_qty: for_qty,
				})
				.then((pick_list) => {
					frappe.model.sync(pick_list);
					frappe.set_route("Form", pick_list.doctype, pick_list.name);
				});

		this.show_prompt_for_qty_input(frm, purpose, {
			qty: max,
			target: __("Pick List"),
		}).then((data) => get_pick_list(data.qty));
	},

	make_consumption_se: function (frm) {
		// the server proposes the qty still to consume
		frappe.call({
			method: "erpnext.manufacturing.doctype.work_order.mapper.make_stock_entry",
			args: {
				work_order_id: frm.doc.name,
				purpose: "Material Consumption for Manufacture",
			},
			callback: function (r) {
				var doclist = frappe.model.sync(r.message);
				frappe.set_route("Form", doclist[0].doctype, doclist[0].name);
			},
		});
	},

	change_work_order_status: function (frm, status) {
		let method_name = status == "Closed" ? "close_work_order" : "stop_unstop";
		frappe.call({
			method: `erpnext.manufacturing.doctype.work_order.work_order.${method_name}`,
			freeze: true,
			freeze_message: __("Updating Work Order status"),
			args: {
				work_order: frm.doc.name,
				status: status,
			},
			callback: function (r) {
				if (r.message) {
					frm.set_value("status", r.message);
					frm.reload_doc();
				}
			},
		});
	},
};

frappe.tour["Work Order"] = [
	{
		fieldname: "production_item",
		title: "Item to Manufacture",
		description: __("Select the Item to be manufactured."),
	},
	{
		fieldname: "bom_no",
		title: "BOM No",
		description: __(
			"The default BOM for that item will be fetched by the system. You can also change the BOM."
		),
	},
	{
		fieldname: "qty",
		title: "Qty to Manufacture",
		description: __(
			"Enter the quantity to manufacture. Raw material Items will be fetched only when this is set."
		),
	},
	{
		fieldname: "use_multi_level_bom",
		title: "Use Multi-Level BOM",
		description: __(
			"This is enabled by default. If you want to plan materials for sub-assemblies of the Item you're manufacturing leave this enabled. If you plan and manufacture the sub-assemblies separately, you can disable this checkbox."
		),
	},
	{
		fieldname: "source_warehouse",
		title: "Source Warehouse",
		description: __(
			"The warehouse where you store your raw materials. Each required item can have a separate source warehouse. Group warehouse also can be selected as source warehouse. On submission of the Work Order, the raw materials will be reserved in these warehouses for production usage."
		),
	},
	{
		fieldname: "fg_warehouse",
		title: "Target Warehouse",
		description: __("The warehouse where you store finished Items before they are shipped."),
	},
	{
		fieldname: "wip_warehouse",
		title: "Work-in-Progress Warehouse",
		description: __(
			"The warehouse where your Items will be transferred when you begin production. Group Warehouse can also be selected as a Work in Progress warehouse."
		),
	},
	{
		fieldname: "scrap_warehouse",
		title: "Scrap Warehouse",
		description: __("If the BOM results in Scrap material, the Scrap Warehouse needs to be selected."),
	},
	{
		fieldname: "required_items",
		title: "Required Items",
		description: __(
			"All the required items (raw materials) will be fetched from BOM and populated in this table. Here you can also change the Source Warehouse for any item. And during the production, you can track transferred raw materials from this table."
		),
	},
	{
		fieldname: "planned_start_date",
		title: "Planned Start Date",
		description: __(
			"Set the Planned Start Date (an Estimated Date at which you want the Production to begin)"
		),
	},
	{
		fieldname: "operations",
		title: "Operations",
		description: __(
			"If the selected BOM has Operations mentioned in it, the system will fetch all Operations from BOM, these values can be changed."
		),
	},
];

erpnext.work_order.render_linked_lists = function (frm) {
	if (!frm.wo_linked_lists) {
		frm.wo_linked_lists = new erpnext.work_order.LinkedLists(frm);
	}
	frm.wo_linked_lists.render();
};

// Same conditions as the "Material Request" toolbar button in set_custom_buttons().
erpnext.work_order.can_create_material_request = function (frm) {
	const doc = frm.doc;
	if (doc.docstatus !== 1) return false;
	if (["Closed", "Completed", "Stopped"].includes(doc.status)) return false;
	if (doc.track_semi_finished_goods) return false;
	if (doc.skip_transfer || doc.transfer_material_against === "Job Card") return false;

	return (doc.required_items || []).some((item) => flt(item.transferred_qty) < flt(item.required_qty));
};

// EmbeddedList with an action in the empty state. Lazy: the class only exists once
// embedded_list.bundle.js has loaded.
erpnext.work_order.get_embedded_list_class = function () {
	if (erpnext.work_order._EmbeddedListWithEmptyAction) {
		return erpnext.work_order._EmbeddedListWithEmptyAction;
	}

	erpnext.work_order._EmbeddedListWithEmptyAction = class extends frappe.ui.EmbeddedList {
		toggle_result_area() {
			super.toggle_result_area();

			const has_rows = this.data.length > 0;
			const searched = this._all_data && this._all_data.length > 0;
			if (has_rows || searched || !this.empty_state_action) return;

			const $empty = frappe.ui.empty_state({
				icon: this.empty_icon,
				title: this.empty_message,
				description: this.empty_description,
				actions: [this.empty_state_action],
			});
			this.$no_result.replaceWith($empty);
			this.$no_result = $empty;
			this.$no_result.toggle(true);
		}
	};

	return erpnext.work_order._EmbeddedListWithEmptyAction;
};

erpnext.work_order.LinkedLists = class WorkOrderLinkedLists {
	constructor(frm) {
		this.frm = frm;
		this.lists = {};
		this.tabs = {
			job_card_tab: {
				html_field: "job_card_list_html",
				doctype: "Job Card",
				list_overrides: {
					get_page: (args) => erpnext.work_order.get_job_card_page(this.frm, args),
					after_render() {
						erpnext.work_order.bind_job_card_timer_actions(this);
						// render() skips render_more when there are no rows
						if (!this.data.length) erpnext.work_order.sync_job_card_rows(this);
					},
					// also runs on Load More, which skips after_render
					render_more() {
						this.constructor.prototype.render_more.call(this);
						erpnext.work_order.sync_job_card_rows(this);
					},
				},
				columns: [
					{
						label: __("Job Card"),
						fieldname: "name",
						type: "link",
						route: (row) => ["Form", "Job Card", row.name],
					},
					{ label: __("Operation"), fieldname: "operation" },
					{ label: __("Workstation"), fieldname: "workstation" },
					{ label: __("For Qty"), fieldname: "for_quantity", align: "right" },
					{
						label: __("Status"),
						render: (row) => {
							const [label, color] = frappe.get_indicator(row, "Job Card") || [
								row.status,
								"gray",
							];
							return frappe.ui.badge.html({ label, theme: color });
						},
					},
					{
						label: __("Time"),
						width: "1%",
						render: (row) => erpnext.work_order.job_card_time_html(row),
					},
					{
						label: "",
						width: "1%",
						render: (row) => erpnext.work_order.job_card_actions_html(row),
					},
				],
			},
			material_request_tab: {
				html_field: "material_request_list_html",
				doctype: "Material Request",
				fields: ["name", "status", "material_request_type", "transaction_date"],
				empty_message: __("No Material Request created"),
				empty_description: __("Create your first Material Request to get started."),
				can_add: (frm) => erpnext.work_order.can_create_material_request(frm),
				empty_state_action: {
					label: __("Create Material Request"),
					icon: "plus",
					onclick: () => erpnext.work_order.make_material_request(this.frm),
				},
				columns: [
					{
						label: __("Material Request"),
						fieldname: "name",
						type: "link",
						route: (row) => ["Form", "Material Request", row.name],
					},
					{ label: __("Type"), fieldname: "material_request_type" },
					{
						label: __("Date"),
						render: (row) => frappe.format(row.transaction_date, { fieldtype: "Date" }),
					},
					{ label: __("Status"), fieldname: "status", type: "badge" },
				],
			},
			stock_entry_tab: {
				html_field: "stock_entry_list_html",
				doctype: "Stock Entry",
				fields: ["name", "stock_entry_type", "posting_date", "docstatus"],
				columns: [
					{
						label: __("Stock Entry"),
						fieldname: "name",
						type: "link",
						route: (row) => ["Form", "Stock Entry", row.name],
					},
					{ label: __("Purpose"), fieldname: "stock_entry_type" },
					{
						label: __("Date"),
						render: (row) => frappe.format(row.posting_date, { fieldtype: "Date" }),
					},
					{
						label: __("Status"),
						render: (row) =>
							frappe.ui.badge.html({
								label: { 0: __("Draft"), 1: __("Submitted"), 2: __("Cancelled") }[
									row.docstatus
								],
								theme: { 0: "gray", 1: "green", 2: "red" }[row.docstatus],
							}),
					},
				],
			},
		};
	}

	render() {
		if (this.frm.is_new()) {
			Object.values(this.tabs).forEach((cfg) => {
				const wrapper = this.frm.fields_dict[cfg.html_field]?.$wrapper;
				wrapper &&
					wrapper
						.empty()
						.append(
							$('<div class="text-muted">').text(
								__("Save the Work Order to view linked documents.")
							)
						);
			});
			return;
		}

		frappe
			.require("embedded_list.bundle.js")
			.then(() => {
				this._loaded = true;
				this.stop_timers();
				this.lists = {};
				this.load_active_tab();
			})
			.catch((e) => {
				console.error("Work Order: failed to load embedded_list.bundle.js", e);
			});
	}

	build(tab_fieldname) {
		const cfg = this.tabs[tab_fieldname];
		if (!cfg) return;
		if (this.lists[tab_fieldname]) return;

		const wrapper = this.frm.fields_dict[cfg.html_field]?.$wrapper;
		if (!wrapper) return;
		wrapper.empty();

		const can_add = !cfg.can_add || cfg.can_add(this.frm);

		const opts = {
			wrapper,
			doctype: cfg.doctype,
			filters: { work_order: this.frm.doc.name },
			fields: cfg.fields,
			columns: cfg.columns,
			order_by: "creation desc",
			add_button: can_add ? cfg.add_button : undefined,
			empty_state_action: can_add ? cfg.empty_state_action : undefined,
			empty_description: cfg.empty_description,
			empty_message: cfg.empty_message || __("No {0} linked to this Work Order.", [__(cfg.doctype)]),
			...cfg.list_overrides,
		};
		const ListClass = erpnext.work_order.get_embedded_list_class();
		const list = new ListClass(opts);
		this.lists[tab_fieldname] = list;

		if (tab_fieldname === "job_card_tab") {
			// Load Job Card's list settings first so the status badge can reuse its
			// indicator colors on the very first render.
			frappe.model.with_doctype("Job Card", () => list.refresh());
			return;
		}

		list.refresh();
	}

	load_active_tab() {
		if (!this._loaded || this.frm.is_new()) return;
		const active = this.frm.get_active_tab && this.frm.get_active_tab();
		const fieldname = active?.df?.fieldname;
		if (fieldname && this.tabs[fieldname]) {
			this.build(fieldname);
		}
	}

	stop_timers() {
		Object.values(this.lists).forEach((list) => erpnext.work_order.stop_job_card_ticker(list));
	}
};

erpnext.work_order.get_job_card_page = function (frm, { start, page_length, txt }) {
	return frappe
		.xcall("erpnext.manufacturing.doctype.job_card.timer.get_work_order_job_cards", {
			work_order: frm.doc.name,
			start,
			page_length,
			txt,
		})
		.then(erpnext.work_order.stamp_fetched_at);
};

// keep in sync with SEARCH_FIELDS in job_card/timer.py
erpnext.work_order.JOB_CARD_SEARCH_FIELDS = ["name", "operation", "workstation", "status"];

erpnext.work_order.job_card_matches_search = function (row, txt) {
	const term = txt.toLowerCase();
	return erpnext.work_order.JOB_CARD_SEARCH_FIELDS.some((field) =>
		String(row[field] ?? "")
			.toLowerCase()
			.includes(term)
	);
};

erpnext.work_order.stamp_fetched_at = function (rows) {
	const fetched_at = Date.now();
	rows.forEach((row) => (row.fetched_at = fetched_at));
	return rows;
};

erpnext.work_order.JOB_CARD_TIMER_ACTIONS = {
	start: { icon: "play", label: __("Start") },
	resume: { icon: "play", label: __("Resume") },
	pause: { icon: "pause", label: __("Pause") },
	// opens the form: completing needs its quantity dialog
	complete: {
		icon: "check",
		label: __("Complete"),
		title: __("Complete in Job Card"),
		show_label: true,
	},
};

erpnext.work_order.get_job_card_row_actions = function (row) {
	if (!row.timer_action) return [];
	return row.timer_action === "pause" ? ["pause", "complete"] : [row.timer_action];
};

erpnext.work_order.job_card_time_html = function (row) {
	return `<span class="job-card-timer${row.is_running ? "" : " text-muted"}"
		style="font-variant-numeric: tabular-nums;"
		data-job-card="${frappe.utils.escape_html(row.name)}">${erpnext.work_order.format_job_card_elapsed(
		row
	)}</span>`;
};

erpnext.work_order.job_card_actions_html = function (row) {
	const name = frappe.utils.escape_html(row.name);
	const buttons = erpnext.work_order
		.get_job_card_row_actions(row)
		.map((action_name) => {
			const action = erpnext.work_order.JOB_CARD_TIMER_ACTIONS[action_name];
			return frappe.ui.button.html({
				label: action.show_label ? action.label : "",
				icon: action.icon,
				size: "xs",
				title: action.title || action.label,
				// button.html escapes attrs itself
				attrs: { "data-timer-action": action_name, "data-job-card": row.name },
			});
		})
		.join("");

	return `<span class="job-card-actions inline-flex gap-1 embedded-list-hover-reveal" data-job-card="${name}">${buttons}</span>`;
};

// in-progress cards, else the next card to start, keep buttons visible; the rest on hover
erpnext.work_order.show_persistent_job_card_actions = function (list) {
	const persistent = erpnext.work_order.get_persistent_job_cards(list.data);
	list.$wrapper.find(".job-card-actions").each((_, element) => {
		const $actions = $(element);
		$actions.toggleClass("embedded-list-hover-reveal", !persistent.has($actions.attr("data-job-card")));
	});
};

erpnext.work_order.get_persistent_job_cards = function (rows) {
	const in_progress = rows.filter((row) => ["pause", "resume"].includes(row.timer_action));
	if (in_progress.length) {
		return new Set(in_progress.map((row) => row.name));
	}

	// rows come in operation order, so the first startable one is next
	const next = rows.find((row) => row.timer_action === "start");
	return new Set(next ? [next.name] : []);
};

erpnext.work_order.format_job_card_elapsed = function (row) {
	const live_seconds = (row.open_log_count * (Date.now() - row.fetched_at)) / 1000;
	const total = Math.floor(row.elapsed_seconds + live_seconds);
	const pad = (n) => String(n).padStart(2, "0");
	return `${pad(Math.floor(total / 3600))}:${pad(Math.floor((total % 3600) / 60))}:${pad(total % 60)}`;
};

erpnext.work_order.bind_job_card_timer_actions = function (list) {
	list.$wrapper.off("click.job_card_timer").on("click.job_card_timer", "[data-timer-action]", (e) => {
		e.preventDefault();
		e.stopPropagation();
		const $button = $(e.currentTarget);
		const row = list.data.find((r) => r.name === $button.attr("data-job-card"));
		if (!row) return;

		erpnext.work_order.run_once_per_job_card(list, row.name, () =>
			erpnext.work_order.run_job_card_timer_action(list, row, $button.attr("data-timer-action"))
		);
	});
};

// ignores repeat clicks while a card's action runs
erpnext.work_order.run_once_per_job_card = function (list, job_card, run) {
	list.pending_job_cards = list.pending_job_cards || new Set();
	if (list.pending_job_cards.has(job_card)) return;

	list.pending_job_cards.add(job_card);
	const $buttons = list.$wrapper
		.find(`[data-timer-action][data-job-card="${CSS.escape(job_card)}"]`)
		.prop("disabled", true);

	Promise.resolve()
		.then(run)
		.finally(() => {
			list.pending_job_cards.delete(job_card);
			$buttons.prop("disabled", false);
		});
};

erpnext.work_order.run_job_card_timer_action = function (list, row, action) {
	const now = frappe.datetime.system_datetime();
	if (action === "complete") {
		return frappe.set_route("Form", "Job Card", row.name);
	}
	if (action === "start") {
		return erpnext.work_order.start_job_card(list, row);
	}
	if (action === "pause") {
		return erpnext.work_order.update_job_card(list, row.name, "pause_job", { end_time: now });
	}
	return erpnext.work_order.update_job_card(list, row.name, "resume_job", { start_time: now });
};

erpnext.work_order.sync_job_card_rows = function (list) {
	erpnext.work_order.show_persistent_job_card_actions(list);
	erpnext.work_order.sync_job_card_ticker(list);
};

// ticks only while a loaded row has an open log
erpnext.work_order.sync_job_card_ticker = function (list) {
	list.ticking_rows = list.data.filter((row) => row.open_log_count > 0);
	if (!list.ticking_rows.length) {
		erpnext.work_order.stop_job_card_ticker(list);
		return;
	}
	if (list.timer_interval) return;

	list.timer_interval = setInterval(() => {
		if (document.hidden || !list.$wrapper.is(":visible")) return;
		list.ticking_rows.forEach((row) => {
			list.$wrapper
				.find(`.job-card-timer[data-job-card="${CSS.escape(row.name)}"]`)
				.text(erpnext.work_order.format_job_card_elapsed(row));
		});
	}, 1000);
};

erpnext.work_order.stop_job_card_ticker = function (list) {
	clearInterval(list.timer_interval);
	list.timer_interval = null;
};

erpnext.work_order.start_job_card = function (list, row) {
	const start = (employees) =>
		erpnext.work_order.update_job_card(list, row.name, "start_timer", {
			start_time: frappe.datetime.system_datetime(),
			employees,
		});

	if (row.employees.length) {
		return start(row.employees.map((employee) => ({ employee })));
	}

	// start time is taken on submit, so picking operators isn't counted
	return new Promise((resolve) => {
		let request = null;
		const dialog = frappe.prompt(
			{
				fieldtype: "Table MultiSelect",
				label: __("Select Employees"),
				options: "Job Card Time Log",
				fieldname: "employees",
				reqd: 1,
				filters: { status: "Active" },
			},
			(values) => (request = start(values.employees)),
			__("Assign Job to Employee")
		);
		// onhide fires before the submit callback
		dialog.onhide = () => setTimeout(() => resolve(request));
	});
};

erpnext.work_order.update_job_card = function (list, job_card, method, args) {
	const reload_row = () =>
		frappe
			.xcall("erpnext.manufacturing.doctype.job_card.timer.get_job_card_timer", { job_card })
			.then((row) => erpnext.work_order.replace_job_card_row(list, row));

	return (
		frappe
			.xcall("erpnext.manufacturing.doctype.workstation.workstation.update_job_card", {
				job_card,
				method,
				...args,
			})
			// a failure often means the card changed elsewhere; xcall has shown the error already
			.then(reload_row, reload_row)
	);
};

erpnext.work_order.replace_job_card_row = function (list, row) {
	erpnext.work_order.stamp_fetched_at([row]);
	const index = list.data.findIndex((r) => r.name === row.name);
	if (index === -1) return;

	const txt = list.search_term();
	if (txt && !erpnext.work_order.job_card_matches_search(row, txt)) {
		erpnext.work_order.remove_job_card_row(list, index);
		return;
	}

	list.data[index] = row;
	list._all_data[index] = row;
	list.$wrapper.find(`tr[data-row-idx="${index}"]`).replaceWith(list.build_row_html(row, index));
	erpnext.work_order.sync_job_card_rows(list);
};

// render() shows one page; render back the rest of the loaded rows
erpnext.work_order.remove_job_card_row = function (list, index) {
	list.data.splice(index, 1);
	list._all_data.splice(index, 1);

	list.render();
	while (list.rendered_count < list.data.length) {
		list.render_more();
	}
	list.after_render();
	list.toggle_result_area();
};
