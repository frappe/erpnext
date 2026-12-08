// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors // License: GNU General Public License v3. See license.txt

frappe.provide("erpnext.stock");
frappe.provide("erpnext.accounts.dimensions");

erpnext.landed_cost_taxes_and_charges.setup_triggers("Stock Entry");

function set_warehouse_queries(frm) {
	frm.set_query("from_warehouse", () => source_warehouse_query(frm));
	frm.set_query("to_warehouse", () => target_warehouse_query(frm));
	frm.set_query("t_warehouse", "items", () => target_warehouse_query(frm));

	frm.set_query("s_warehouse", "items", function () {
		// a Quality Control Release drains quarantine; everything else avoids it
		if (frm.doc.purpose === "Quality Control Release") {
			return {
				filters: {
					warehouse_type: "Quality",
					is_group: 0,
					company: frm.doc.company,
				},
			};
		}
		return source_warehouse_query(frm);
	});
}

function target_warehouse_query(frm) {
	if (frm.doc.purpose === "Material Transfer" && frm.doc.add_to_transit) {
		return {
			filters: {
				warehouse_type: "Transit",
				is_group: 0,
				company: frm.doc.company,
			},
		};
	}
	// a Quality Control Release may also send rejected stock to a Rejected
	// warehouse; everything else avoids quarantine
	if (frm.doc.purpose === "Quality Control Release") {
		return {
			filters: {
				warehouse_type: ["!=", "Quality"],
				is_group: 0,
				company: frm.doc.company,
			},
		};
	}
	return erpnext.queries.warehouse(frm.doc);
}

function source_warehouse_query(frm) {
	const query = erpnext.queries.source_warehouse(frm.doc);
	if (frm.__sample_retention_warehouse) {
		query.filters.push(["Warehouse", "name", "!=", frm.__sample_retention_warehouse]);
	}
	return query;
}

frappe.ui.form.on("Stock Entry", {
	setup: function (frm) {
		frm.ignore_doctypes_on_cancel_all = ["Serial and Batch Bundle"];

		frm.trigger("toggle_enable_for_stock_uom_qty");

		frm.set_indicator_formatter("item_code", function (doc) {
			if (!doc.s_warehouse) {
				return "blue";
			} else {
				return flt(doc.transfer_qty, precision("transfer_qty", doc)) <= doc.actual_qty
					? "green"
					: "orange";
			}
		});

		frm.set_query("work_order", function () {
			return {
				query: "erpnext.stock.doctype.stock_entry.stock_entry.get_pending_work_orders",
				filters: {
					company: frm.doc.company,
					purpose: frm.doc.purpose,
				},
			};
		});

		frm.set_query("outgoing_stock_entry", function () {
			return {
				filters: [
					["Stock Entry", "docstatus", "=", 1],
					["Stock Entry", "per_transferred", "<", "100"],
				],
			};
		});

		frm.set_query("source_stock_entry", function () {
			return {
				filters: {
					purpose: "Manufacture",
					docstatus: 1,
					work_order: frm.doc.work_order || undefined,
				},
			};
		});

		frm.set_query("source_warehouse_address", function () {
			return {
				query: "erpnext.controllers.queries.get_warehouse_address",
				filters: {
					warehouse: frm.doc.from_warehouse,
				},
			};
		});

		frm.set_query("target_warehouse_address", function () {
			return {
				query: "erpnext.controllers.queries.get_warehouse_address",
				filters: {
					warehouse: frm.doc.to_warehouse,
				},
			};
		});

		set_warehouse_queries(frm);

		frm.set_query("batch_no", "items", function (doc, cdt, cdn) {
			let item = locals[cdt][cdn];

			if (!item.item_code) {
				frappe.throw(__("Please enter Item Code to get Batch Number"));
			} else {
				const filters = {
					item_code: item.item_code,
					posting_date: frm.doc.posting_date || frappe.datetime.nowdate(),
					posting_time: frm.doc.posting_time || frappe.datetime.now_time(),
				};

				// User could want to select a manually created empty batch (no warehouse)
				// or a pre-existing batch
				if (frm.doc.purpose != "Material Receipt") {
					filters["warehouse"] = item.s_warehouse || item.t_warehouse;
				}

				if (!item.s_warehouse && item.t_warehouse) {
					filters["is_inward"] = 1;
				}

				if (["Material Receipt", "Material Transfer", "Material Issue"].includes(doc.purpose)) {
					filters["include_expired_batches"] = 1;
				}

				return {
					query: "erpnext.controllers.queries.get_batch_no",
					filters: filters,
				};
			}
		});

		frm.set_query("serial_and_batch_bundle", "items", (doc, cdt, cdn) => {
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

		frm.set_query("project", "items", function (doc) {
			return {
				query: "erpnext.controllers.queries.get_project_name",
				filters: {
					company: doc.company,
				},
			};
		});

		frm.set_query("project", function (doc) {
			return {
				query: "erpnext.controllers.queries.get_project_name",
				filters: {
					company: doc.company,
				},
			};
		});

		erpnext.accounts.dimensions.setup_dimension_filters(frm, frm.doctype);

		if (frappe.boot.sysdefaults.disable_serial_no_and_batch_selector) {
			frappe.flags.hide_serial_batch_dialog = true;
		}
		attach_bom_items(frm.doc.bom_no);

		if (!check_should_not_attach_bom_items(frm.doc.bom_no)) {
			erpnext.accounts.dimensions.update_dimension(frm, frm.doctype);
		}

		if (frm.doc.purpose == "Receive from Customer") {
			frm.set_query("against_fg", "items", function () {
				return {
					query: "erpnext.controllers.subcontracting_inward_controller.get_fg_reference_names",
					filters: {
						parent: frm.doc.subcontracting_inward_order,
					},
				};
			});
		}

		if (frm.doc.job_card && frm.doc.purpose === "Manufacture") {
			frm.set_df_property("fg_completed_qty", "read_only", 1);
			frm.set_df_property("get_items", "hidden", 1);
		}

		if (frm.doc.pick_list) {
			frm.set_df_property("get_items", "hidden", 1);
			if (!frm.doc.job_card) {
				frm.set_df_property("fg_completed_qty", "read_only", 1);
			}
		}
	},

	setup_quality_inspection: function (frm) {
		if (frm.doc.docstatus === 1 && frappe.model.can_create("Quality Inspection")) {
			erpnext.utils.add_quality_control_lot_buttons(frm);
		}

		// inspection requirements come from the item quality triggers
		if (
			!frm.is_new() &&
			frm.doc.docstatus === 0 &&
			frm.doc.purpose !== "Quality Control Release" &&
			frappe.model.can_create("Quality Inspection")
		) {
			frm.add_custom_button(
				__("Quality Inspection(s)"),
				() => {
					let transaction_controller = new erpnext.TransactionController({ frm: frm });
					transaction_controller.make_quality_inspection();
				},
				__("Create")
			);
			frm.page.set_inner_btn_group_as_primary(__("Create"));
		}

		let quality_inspection_field = frm.get_docfield("items", "quality_inspection");
		quality_inspection_field.get_route_options_for_new_doc = function (row) {
			if (frm.is_new()) return {};
			return {
				inspection_type: "Incoming",
				reference_type: frm.doc.doctype,
				reference_name: frm.doc.name,
				child_row_reference: row.doc.name,
				item_code: row.doc.item_code,
				description: row.doc.description,
				serial_no: row.doc.serial_no,
				batch_no: row.doc.batch_no,
			};
		};

		frm.set_query("quality_inspection", "items", function (doc, cdt, cdn) {
			var d = locals[cdt][cdn];

			return {
				query: "erpnext.stock.doctype.quality_inspection.quality_inspection.quality_inspection_query",
				filters: {
					item_code: d.item_code,
					reference_name: doc.name,
					child_row_reference: d.name,
				},
			};
		});
	},

	source_stock_entry: async function (frm) {
		if (!frm.doc.source_stock_entry || frm.doc.purpose !== "Disassemble") return;

		if (frm._via_source_stock_entry) {
			frm.call({
				doc: frm.doc,
				method: "get_items",
				callback: function (r) {
					if (!r.exc) refresh_field("items");
				},
			});
			frm._via_source_stock_entry = false;
			return;
		}

		let available_qty = await frappe.xcall(
			"erpnext.manufacturing.doctype.work_order.work_order.get_disassembly_available_qty",
			{ stock_entry_name: frm.doc.source_stock_entry },
			"GET"
		);

		// triggers get_items() via its onchange
		await frm.set_value("fg_completed_qty", available_qty);
	},

	outgoing_stock_entry: function (frm) {
		frappe.call({
			doc: frm.doc,
			method: "set_items_for_stock_in",
			callback: function () {
				refresh_field("items");
			},
		});
	},

	toggle_enable_for_stock_uom_qty: function (frm) {
		frappe.call({
			method: "erpnext.stock.doctype.stock_settings.stock_settings.get_enable_stock_uom_editing",
			type: "GET",
			callback: (r) => {
				if (r.message) {
					frm.fields_dict["items"].grid.toggle_enable(
						"transfer_qty",
						r.message.allow_to_edit_stock_uom_qty_for_stock_entry
					);
				}
			},
		});
	},

	refresh: function (frm) {
		frm.trigger("get_items_from_transit_entry");
		frm.trigger("toggle_warehouse_fields");
		frm.trigger("toggle_weight_per_piece");

		// only BOM-less rows are editable, and they cannot allocate a BOM percentage;
		// read-only rows from a BOM still display their stored % of Component Cost
		frm.fields_dict.items.grid.update_docfield_property("valuation_type", "options", [
			"Valuation Rate",
			"Manual",
		]);
		erpnext.toggle_serial_batch_fields(frm);

		if (
			!frm.doc.docstatus &&
			!frm.doc.subcontracting_inward_order &&
			frm.doc.purpose !== "Quality Control Release"
		) {
			frm.trigger("validate_purpose_consumption");
			frm.add_custom_button(
				__("Material Request"),
				function () {
					frappe.model.with_doctype("Material Request", function () {
						var mr = frappe.model.get_new_doc("Material Request");
						var items = frm.get_field("items").grid.get_selected_children();
						if (!items.length) {
							items = frm.doc.items;
						}

						mr.work_order = frm.doc.work_order;
						items.forEach(function (item) {
							var mr_item = frappe.model.add_child(mr, "items");
							mr_item.item_code = item.item_code;
							mr_item.item_name = item.item_name;
							mr_item.uom = item.uom;
							mr_item.stock_uom = item.stock_uom;
							mr_item.conversion_factor = item.conversion_factor;
							mr_item.item_group = item.item_group;
							mr_item.description = item.description;
							mr_item.image = item.image;
							mr_item.qty = item.qty;
							mr_item.warehouse = item.s_warehouse;
							mr_item.required_date = frappe.datetime.nowdate();
						});
						frappe.set_route("Form", "Material Request", mr.name);
					});
				},
				__("Create")
			);
		}

		if (frm.doc.items) {
			const has_alternative = frm.doc.items.find((i) => i.allow_alternative_item === 1);

			if (frm.doc.docstatus == 0 && has_alternative) {
				frm.add_custom_button(
					__("Alternate Item"),
					() => {
						erpnext.utils.select_alternate_items({
							frm: frm,
							child_docname: "items",
							warehouse_field: "s_warehouse",
							child_doctype: "Stock Entry Detail",
							original_item_field: "original_item",
							condition: (d) => {
								if (d.s_warehouse && d.allow_alternative_item) {
									return true;
								}
							},
						});
					},
					__("Actions")
				);
			}
		}

		if (frm.doc.docstatus === 1) {
			if (
				frm.doc.add_to_transit &&
				frm.doc.purpose == "Material Transfer" &&
				frm.doc.per_transferred < 100
			) {
				frm.add_custom_button(__("End Transit"), function () {
					frappe.model.open_mapped_doc({
						method: "erpnext.stock.doctype.stock_entry.stock_entry.make_stock_in_entry",
						frm: frm,
					});
				});
			}

			if (frm.doc.per_transferred > 0) {
				frm.add_custom_button(
					__("Received Stock Entries"),
					function () {
						frappe.route_options = {
							outgoing_stock_entry: frm.doc.name,
							docstatus: ["!=", 2],
						};

						frappe.set_route("List", "Stock Entry");
					},
					__("View")
				);
			}

			if (frm.doc.purpose === "Manufacture") {
				frm.add_custom_button(
					__("Disassemble"),
					async function () {
						let available_qty = await frappe.xcall(
							"erpnext.manufacturing.doctype.work_order.work_order.get_disassembly_available_qty",
							{ stock_entry_name: frm.doc.name },
							"GET"
						);
						frappe.prompt(
							{
								fieldtype: "Float",
								label: __("Qty to Disassemble"),
								fieldname: "qty",
								default: available_qty,
								description: __("Max: {0}", [available_qty]),
							},
							async (data) => {
								if (frm.doc.work_order) {
									let stock_entry = await frappe.xcall(
										"erpnext.manufacturing.doctype.work_order.mapper.make_stock_entry",
										{
											work_order_id: frm.doc.work_order,
											purpose: "Disassemble",
											qty: data.qty,
											source_stock_entry: frm.doc.name,
										},
										"QUERY"
									);
									if (stock_entry) {
										frappe.model.sync(stock_entry);
										frappe.set_route("Form", stock_entry.doctype, stock_entry.name);
									}
								} else {
									let se = frappe.model.get_new_doc("Stock Entry");
									se.company = frm.doc.company;
									se.stock_entry_type = "Disassemble";
									se.purpose = "Disassemble";
									se.source_stock_entry = frm.doc.name;
									se.from_bom = frm.doc.from_bom;
									se.bom_no = frm.doc.bom_no;
									se.fg_completed_qty = data.qty;
									frm._via_source_stock_entry = true;

									frappe.set_route("Form", "Stock Entry", se.name);
								}
							},
							__("Disassemble"),
							__("Create")
						);
					},
					__("Create")
				);
			}
		}

		// mapped on draft; after submit, only the raw materials left unmapped can be mapped
		if (frm.doc.docstatus < 2 && !frm.is_new() && ["Manufacture", "Repack"].includes(frm.doc.purpose)) {
			frm.add_custom_button(
				__("Map Raw Materials to Finished Goods"),
				() => frm.trigger("map_raw_materials_to_finished_goods"),
				__("Actions")
			);
		}

		if (frm.doc.docstatus === 0 && !frm.doc.subcontracting_inward_order) {
			frm.add_custom_button(
				__("Purchase Invoice"),
				function () {
					erpnext.utils.map_current_doc({
						method: "erpnext.accounts.doctype.purchase_invoice.mapper.make_stock_entry",
						source_doctype: "Purchase Invoice",
						target: frm,
						date_field: "posting_date",
						setters: {
							supplier: frm.doc.supplier || undefined,
						},
						get_query_filters: {
							docstatus: 1,
						},
					});
				},
				__("Get Items From")
			);

			frm.add_custom_button(
				__("Material Request"),
				function () {
					const allowed_request_types = [
						"Material Transfer",
						"Material Issue",
						"Customer Provided",
					];
					const depends_on_condition = "eval:doc.material_request_type==='Customer Provided'";
					const d = erpnext.utils.map_current_doc({
						method: "erpnext.stock.doctype.material_request.mapper.make_stock_entry",
						source_doctype: "Material Request",
						target: frm,
						date_field: "schedule_date",
						setters: [
							{
								fieldtype: "Select",
								label: __("Purpose"),
								options: allowed_request_types.join("\n"),
								fieldname: "material_request_type",
								default: "Material Transfer",
								mandatory: 1,
								change() {
									if (this.value === "Customer Provided") {
										d.dialog.get_field("customer").set_focus();
									}
								},
							},
							{
								fieldtype: "Link",
								label: __("Customer"),
								options: "Customer",
								fieldname: "customer",
								depends_on: depends_on_condition,
								mandatory_depends_on: depends_on_condition,
							},
						],
						get_query_filters: {
							docstatus: 1,
							material_request_type: ["in", allowed_request_types],
							status: ["not in", ["Transferred", "Issued", "Cancelled", "Stopped"]],
						},
					});
				},
				__("Get Items From")
			);
		}

		if (
			frm.doc.docstatus === 0 &&
			frm.doc.purpose == "Material Issue" &&
			!frm.doc.subcontracting_inward_order
		) {
			frm.add_custom_button(
				__("Expired Batches"),
				function () {
					frappe.call({
						method: "erpnext.stock.doctype.stock_entry.services.serial_batch.get_expired_batch_items",
						type: "GET",
						freeze: true,
						callback: function (r) {
							if (!r.exc && r.message) {
								frm.set_value("items", []);
								r.message.forEach(function (element) {
									let d = frm.add_child("items");
									d.item_code = element.item;
									d.s_warehouse = element.warehouse;
									d.qty = element.qty;
									d.uom = element.stock_uom;
									d.conversion_factor = 1;
									d.batch_no = element.batch_no;
									d.transfer_qty = element.qty;
									frm.refresh_fields();
								});
							}
						},
					});
				},
				__("Get Items From")
			);
		}

		frm.events.show_bom_custom_button(frm);

		if (frm.doc.company) {
			frm.trigger("toggle_display_account_head");
		}

		if (
			frm.doc.docstatus == 1 &&
			["Material Receipt", "Manufacture"].includes(frm.doc.purpose) &&
			frm.get_sum("items", "sample_quantity")
		) {
			frm.add_custom_button(
				__("Sample Retention Stock Entry"),
				function () {
					frm.trigger("make_retention_stock_entry");
				},
				__("Create")
			);
		}

		frm.trigger("setup_quality_inspection");
		attach_bom_items(frm.doc.bom_no);

		if (!check_should_not_attach_bom_items(frm.doc.bom_no)) {
			erpnext.accounts.dimensions.update_dimension(frm, frm.doctype);
		}

		frm.set_df_property(
			"items",
			"cannot_add_rows",
			frm.doc.subcontracting_inward_order &&
				[
					"Return Raw Material to Customer",
					"Subcontracting Return",
					"Subcontracting Delivery",
				].includes(frm.doc.purpose)
		);
	},

	get_items_from_transit_entry: function (frm) {
		if (frm.doc.docstatus === 0 && !frm.doc.subcontracting_inward_order) {
			frm.add_custom_button(
				__("Transit Entry"),
				function () {
					erpnext.utils.map_current_doc({
						method: "erpnext.stock.doctype.stock_entry.stock_entry.make_stock_in_entry",
						source_doctype: "Stock Entry",
						target: frm,
						date_field: "posting_date",
						read_only_setters: ["stock_entry_type", "purpose", "add_to_transit"],
						setters: {
							stock_entry_type: "Material Transfer",
							purpose: "Material Transfer",
							add_to_transit: 1,
						},
						get_query_filters: {
							docstatus: 1,
							purpose: "Material Transfer",
							add_to_transit: 1,
							per_transferred: ["<", 100],
						},
					});
				},
				__("Get Items From")
			);
		}
	},

	before_save: function (frm) {
		frm.doc.items.forEach((item) => {
			item.uom = item.uom || item.stock_uom;
		});
	},

	stock_entry_type: function (frm) {
		frm.remove_custom_button("Bill of Materials", "Get Items From");
		frm.events.show_bom_custom_button(frm);
		frm.trigger("add_to_transit");
		frm.trigger("toggle_warehouse_fields");
		frm.trigger("toggle_weight_per_piece");

		frm.fields_dict.items.grid.update_docfield_property(
			"basic_rate",
			"read_only",
			frm.doc.purpose == "Material Receipt" ? 0 : 1
		);
	},

	toggle_weight_per_piece(frm) {
		if (!frm.doc.stock_entry_type || frm.doc.purpose !== "Repack") {
			frm.toggle_display("weight_per_piece", false);
			return;
		}

		frappe.db.get_value("Stock Entry Type", frm.doc.stock_entry_type, "batch_split", (r) => {
			frm.toggle_display("weight_per_piece", cint(r.batch_split));
			frm.toggle_reqd("weight_per_piece", cint(r.batch_split));
		});
	},

	async map_raw_materials_to_finished_goods(frm) {
		const is_submitted = frm.doc.docstatus === 1;
		if (!is_submitted && frm.is_dirty()) {
			await frm.save();
		}

		const method = "erpnext.stock.doctype.stock_entry.services.serial_batch";
		const mapping = await frappe.xcall(
			`${method}.get_fg_mapping`,
			{
				stock_entry: frm.doc.name,
			},
			"GET"
		);
		const fg_rows = mapping.fg_values;
		// the mapping is fixed on submit, so only the raw materials left unmapped can still be mapped
		const raw_materials = is_submitted
			? mapping.raw_materials.filter((row) => !row.fg_serial_no && !row.fg_batch_no)
			: mapping.raw_materials;
		// one unique label per finished good serial / batch, shown by its physical number as the name can
		// be a hash; a serial no and a batch no, or serial nos of different items, can share a number
		const type_label = (fg_field) => (fg_field === "fg_serial_no" ? __("Serial No") : __("Batch No"));
		const is_taken = (label) => label in targets || fg_rows.some((row) => row.label === label);
		const targets = {};
		const labels = {};
		fg_rows.forEach((row) => {
			const shared = fg_rows.some((other) => other !== row && other.label === row.label);
			let label = row.label;
			if (shared || label in targets) {
				// a suffixed label must not match another label or another finished good's physical number
				label = `${row.label} (${type_label(row.fg_field)})`;
				for (let n = 2; is_taken(label); n++) {
					label = `${row.label} (${type_label(row.fg_field)} ${n})`;
				}
			}

			targets[label] = { fg_field: row.fg_field, value: row.value };
			labels[`${row.fg_field}:${row.value}`] = label;
		});
		const get_label = (fg_field, value) => labels[`${fg_field}:${value}`] || "";
		const fg_values = Object.keys(targets);

		if (is_submitted && fg_values.length && mapping.raw_materials.length && !raw_materials.length) {
			frappe.msgprint(__("All raw materials are already mapped to finished goods"));
			return;
		}

		if (!fg_values.length || !raw_materials.length) {
			frappe.msgprint(
				is_submitted
					? __("There are no serial / batch tracked raw materials or finished goods to map")
					: __(
							"Link the Serial and Batch Bundles of the raw materials and finished goods first. If you skip this, they are mapped automatically on submit."
					  )
			);
			return;
		}

		const dialog = new frappe.ui.Dialog({
			title: __("Map Raw Materials to Finished Goods"),
			size: "extra-large",
			fields: [
				{
					fieldtype: "HTML",
					options: `<p class="text-muted">${__(
						"Pick the finished good serial / batch each raw material went into. The Serial No and Batch Traceability report uses this mapping."
					)}</p>`,
				},
				{
					fieldtype: "Table",
					fieldname: "raw_materials",
					label: __("Raw Materials"),
					cannot_add_rows: true,
					cannot_delete_rows: true,
					in_place_edit: true,
					data: raw_materials.map((row) => ({
						...row,
						entry: row.name,
						qty: Math.abs(row.qty),
						fg_value: row.fg_serial_no
							? get_label("fg_serial_no", row.fg_serial_no)
							: row.fg_batch_no
							? get_label("fg_batch_no", row.fg_batch_no)
							: "",
					})),
					fields: [
						{ fieldtype: "Data", fieldname: "entry", hidden: 1 },
						{
							fieldtype: "Link",
							fieldname: "item_code",
							options: "Item",
							label: __("Item Code"),
							in_list_view: 1,
							read_only: 1,
						},
						{
							fieldtype: "Link",
							fieldname: "serial_no",
							options: "Serial No",
							label: __("Serial No"),
							in_list_view: 1,
							read_only: 1,
						},
						{
							fieldtype: "Link",
							fieldname: "batch_no",
							options: "Batch",
							label: __("Batch No"),
							in_list_view: 1,
							read_only: 1,
						},
						{
							fieldtype: "Float",
							fieldname: "qty",
							label: __("Qty"),
							in_list_view: 1,
							read_only: 1,
						},
						{
							fieldtype: "Select",
							fieldname: "fg_value",
							options: ["", ...fg_values].join("\n"),
							label: __("Finished Good Serial / Batch No"),
							in_list_view: 1,
						},
					],
				},
			],
			primary_action_label: __("Save"),
			primary_action: async (values) => {
				const mapping = {};
				(values.raw_materials || []).forEach((row) => {
					mapping[row.entry] = targets[row.fg_value] || null;
				});

				await frappe.xcall(`${method}.set_fg_mapping`, {
					stock_entry: frm.doc.name,
					mapping: mapping,
				});

				dialog.hide();
				frappe.show_alert({ message: __("Mapping saved"), indicator: "green" });
			},
			secondary_action_label: __("Auto Assign"),
			secondary_action: () => {
				const grid = dialog.fields_dict.raw_materials.grid;

				// a single finished good serial / batch takes every raw material
				if (fg_values.length === 1) {
					grid.df.data.forEach((row) => (row.fg_value = fg_values[0]));
					grid.refresh();
					return;
				}

				const rows_by_item = {};
				grid.df.data.forEach((row) => {
					if (row.serial_no) {
						(rows_by_item[row.item_code] ||= []).push(row);
					}
				});

				// split each item's serial nos evenly across the finished goods, in order
				Object.values(rows_by_item).forEach((rows) => {
					if (rows.length % fg_values.length) return;

					const per_fg = rows.length / fg_values.length;
					rows.forEach((row, idx) => {
						row.fg_value = fg_values[Math.floor(idx / per_fg)];
					});
				});

				grid.refresh();
			},
		});

		dialog.show();
	},

	toggle_warehouse_fields(frm) {
		frm.fields_dict["items"].grid.update_docfield_property(
			"s_warehouse",
			"in_list_view",
			!["Material Receipt", "Receive from Customer", "Subcontracting Return"].includes(frm.doc.purpose)
		);

		frm.fields_dict["items"].grid.update_docfield_property(
			"t_warehouse",
			"in_list_view",
			!["Material Issue", "Return Raw Material to Customer", "Subcontracting Delivery"].includes(
				frm.doc.purpose
			)
		);

		frm.fields_dict["items"].grid.reset_grid();
	},

	purpose: function (frm) {
		frm.trigger("validate_purpose_consumption");
		frm.fields_dict.items.grid.refresh();
		frm.cscript.toggle_related_fields(frm.doc);
	},
	cost_center(frm, cdt, cdn) {
		erpnext.utils.copy_value_in_all_rows(frm.doc, cdt, cdn, "items", "cost_center");
	},
	validate_purpose_consumption: function (frm) {
		frappe
			.call({
				method: "erpnext.manufacturing.doctype.manufacturing_settings.manufacturing_settings.is_material_consumption_enabled",
			})
			.then((r) => {
				if (cint(r.message) == 0 && frm.doc.purpose == "Material Consumption for Manufacture") {
					frm.set_value("purpose", "Manufacture");
					frappe.throw(__("Material Consumption is not set in Manufacturing Settings."));
				}
			});
	},

	make_retention_stock_entry: function (frm) {
		frappe.call({
			method: "erpnext.stock.doctype.stock_entry.services.manufacturing.move_sample_to_retention_warehouse",
			args: {
				company: frm.doc.company,
				items: frm.doc.items,
			},
			callback: function (r) {
				if (r.message) {
					var doc = frappe.model.sync(r.message)[0];
					frappe.set_route("Form", doc.doctype, doc.name);
				}
			},
		});
	},

	toggle_display_account_head: function (frm) {
		var enabled = erpnext.is_perpetual_inventory_enabled(frm.doc.company);
		frm.fields_dict["items"].grid.set_column_disp(["cost_center", "expense_account"], enabled);
	},

	set_basic_rate: function (frm, cdt, cdn) {
		const item = locals[cdt][cdn];
		item.transfer_qty = flt(item.qty) * flt(item.conversion_factor);

		// on a receipt the user gives the rate, as the server keeps it
		const has_receipt_rate = frm.doc.purpose == "Material Receipt" && flt(item.basic_rate);
		if (item.set_basic_rate_manually || has_receipt_rate) {
			frm.events.calculate_basic_amount(frm, item);
			return;
		}

		let args = {
			item_code: item.item_code,
			posting_date: frm.doc.posting_date,
			posting_time: frm.doc.posting_time,
			warehouse: cstr(item.s_warehouse) || cstr(item.t_warehouse),
			serial_no: item.serial_no,
			batch_no: item.batch_no,
			company: frm.doc.company,
			qty: item.s_warehouse ? -1 * flt(item.transfer_qty) : flt(item.transfer_qty),
			voucher_type: frm.doc.doctype,
			voucher_no: item.name,
			allow_zero_valuation: 1,
		};

		if (item.batch_no && frm.doc.purpose == "Material Receipt") {
			args.qty = Math.abs(args.qty) * -1;
		}

		if (item.item_code || item.serial_no) {
			frappe.call({
				method: "erpnext.stock.utils.get_incoming_rate",
				type: "QUERY",
				args: {
					args: args,
				},
				callback: function (r) {
					if (
						item.item_code !== args.item_code ||
						(cstr(item.s_warehouse) || cstr(item.t_warehouse)) !== args.warehouse
					)
						return;

					item.__fetched_basic_rate = flt(r.message);
					frappe.model.set_value(cdt, cdn, "basic_rate", r.message || 0.0);
					frm.events.calculate_basic_amount(frm, item);
				},
			});
		}
	},

	get_warehouse_details: function (frm, cdt, cdn) {
		var child = locals[cdt][cdn];
		if (!child.bom_no) {
			const item_code = child.item_code;
			const warehouse = cstr(child.s_warehouse) || cstr(child.t_warehouse);
			frappe.call({
				method: "erpnext.stock.doctype.stock_entry.stock_entry.get_warehouse_details",
				type: "QUERY",
				args: {
					args: {
						item_code: item_code,
						warehouse: warehouse,
						transfer_qty: child.transfer_qty,
						serial_and_batch_bundle: child.serial_and_batch_bundle,
						qty: child.s_warehouse ? -1 * child.transfer_qty : child.transfer_qty,
						posting_date: frm.doc.posting_date,
						posting_time: frm.doc.posting_time,
						company: frm.doc.company,
						voucher_type: frm.doc.doctype,
						voucher_no: child.name,
						allow_zero_valuation: 1,
					},
				},
				callback: function (r) {
					if (
						child.item_code !== item_code ||
						(cstr(child.s_warehouse) || cstr(child.t_warehouse)) !== warehouse
					)
						return;

					if (!r.exc) {
						let fields = ["actual_qty", "basic_rate"];
						// keep a receipt rate the user typed, refresh one the form fetched
						if (frm.doc.purpose == "Material Receipt" && !is_fetched_basic_rate(child)) {
							fields = ["actual_qty"];
						} else {
							child.__fetched_basic_rate = flt(r.message.basic_rate);
						}

						fields.forEach((field) => {
							frappe.model.set_value(cdt, cdn, field, r.message[field] || 0.0);
						});
						frm.events.calculate_basic_amount(frm, child);
					}
				},
			});
		}
	},

	show_bom_custom_button: function (frm) {
		if (
			frm.doc.docstatus === 0 &&
			["Material Issue", "Material Receipt", "Material Transfer", "Send to Subcontractor"].includes(
				frm.doc.purpose
			) &&
			!frm.doc.subcontracting_inward_order
		) {
			frm.add_custom_button(
				__("Bill of Materials"),
				function () {
					frm.events.get_items_from_bom(frm);
				},
				__("Get Items From")
			);
		}
	},

	get_items_from_bom: function (frm) {
		let fields = [
			{
				fieldname: "bom",
				fieldtype: "Link",
				label: __("BOM"),
				options: "BOM",
				reqd: 1,
				get_query: () => {
					return { filters: { docstatus: 1, is_active: 1 } };
				},
			},
			{
				fieldname: "source_warehouse",
				fieldtype: "Link",
				label: __("Source Warehouse"),
				options: "Warehouse",
			},
			{
				fieldname: "target_warehouse",
				fieldtype: "Link",
				label: __("Target Warehouse"),
				options: "Warehouse",
			},
			{ fieldname: "qty", fieldtype: "Float", label: __("Quantity"), reqd: 1, default: 1 },
			{
				fieldname: "fetch_exploded",
				fieldtype: "Check",
				label: __("Fetch exploded BOM (including sub-assemblies)"),
				default: 1,
			},
			{ fieldname: "fetch", label: __("Get Items from BOM"), fieldtype: "Button" },
		];

		// Exclude field 'Target Warehouse' in case of Material Issue
		if (frm.doc.purpose == "Material Issue") {
			fields.splice(2, 1);
		}
		// Exclude field 'Source Warehouse' in case of Material Receipt
		else if (frm.doc.purpose == "Material Receipt") {
			fields.splice(1, 1);
		}

		let d = new frappe.ui.Dialog({
			title: __("Get Items from BOM"),
			fields: fields,
		});
		d.get_input("fetch").on("click", function () {
			let values = d.get_values();
			if (!values) return;
			values["company"] = frm.doc.company;
			if (!frm.doc.company) frappe.throw(__("Company field is required"));
			frappe.call({
				method: "erpnext.manufacturing.doctype.bom.bom.get_bom_items",
				type: "GET",
				args: values,
				callback: function (r) {
					if (!r.message) {
						frappe.throw(__("BOM does not contain any stock item"));
					} else {
						erpnext.utils.remove_empty_first_row(frm, "items");
						$.each(r.message, function (i, item) {
							let d = frappe.model.add_child(frm.doc, "Stock Entry Detail", "items");
							d.item_code = item.item_code;
							d.item_name = item.item_name;
							d.item_group = item.item_group;
							d.s_warehouse = values.source_warehouse;
							d.t_warehouse = values.target_warehouse;
							d.uom = item.stock_uom;
							d.stock_uom = item.stock_uom;
							d.conversion_factor = item.conversion_factor ? item.conversion_factor : 1;
							d.qty = item.qty;
							d.expense_account = item.expense_account;
							d.project = item.project;
							frm.events.set_basic_rate(frm, d.doctype, d.name);
						});
					}
					d.hide();
					refresh_field("items");
				},
			});
		});
		d.show();
	},

	calculate_basic_amount: function (frm, item) {
		item.basic_amount = flt(
			flt(item.transfer_qty) * flt(item.basic_rate),
			precision("basic_amount", item)
		);
		frm.events.calculate_total_additional_costs(frm);
	},

	calculate_total_additional_costs: function (frm) {
		const total_additional_costs = frappe.utils.sum(
			(frm.doc.additional_costs || []).map(function (c) {
				return flt(c.base_amount);
			})
		);

		frm.set_value(
			"total_additional_costs",
			flt(total_additional_costs, precision("total_additional_costs"))
		);
	},

	source_warehouse_address: function (frm) {
		erpnext.utils.get_address_display(frm, "source_warehouse_address", "source_address_display", false);
	},

	target_warehouse_address: function (frm) {
		erpnext.utils.get_address_display(frm, "target_warehouse_address", "target_address_display", false);
	},

	quality_control_lot: function (frm) {
		// picking the lot on a hand-made release prefills what its verdicts
		// allow out: the accepted quantity, its batch and exactly its serials
		if (
			!frm.doc.quality_control_lot ||
			frm.doc.purpose !== "Quality Control Release" ||
			frm.doc.docstatus !== 0
		) {
			return;
		}
		frappe
			.xcall("erpnext.stock.services.quality_release.get_release_prefill_for_lot", {
				lot_name: frm.doc.quality_control_lot,
			})
			.then((prefill) => {
				if (frm.doc.company !== prefill.company) {
					frm.set_value("company", prefill.company);
				}
				frm.clear_table("items");
				frm.add_child("items", prefill.row);
				frm.refresh_field("items");
			});
	},

	add_to_transit: function (frm) {
		// the target query itself branches on add_to_transit (set_warehouse_queries)
		if (frm.doc.purpose == "Material Transfer") {
			if (frm.doc.add_to_transit) {
				frm.set_value("to_warehouse", "");
				(frm.doc.items || []).forEach((item) => {
					if (item.t_warehouse) {
						frappe.model.set_value(item.doctype, item.name, "t_warehouse", "");
					}
				});
				frm.trigger("set_transit_warehouse");
			}
		}
	},

	set_transit_warehouse: function (frm) {
		if (
			frm.doc.add_to_transit &&
			frm.doc.purpose == "Material Transfer" &&
			!frm.doc.to_warehouse &&
			frm.doc.from_warehouse
		) {
			// prefer the source warehouse's in-transit default, then the company's
			frappe.db.get_value("Warehouse", frm.doc.from_warehouse, "default_in_transit_warehouse", (r) => {
				if (r.default_in_transit_warehouse) {
					frm.set_value("to_warehouse", r.default_in_transit_warehouse);
				} else if (frm.doc.company) {
					frappe.db.get_value("Company", frm.doc.company, "default_in_transit_warehouse", (res) => {
						if (res.default_in_transit_warehouse) {
							frm.set_value("to_warehouse", res.default_in_transit_warehouse);
						}
					});
				}
			});
		}
	},

	apply_putaway_rule: function (frm) {
		if (frm.doc.apply_putaway_rule) erpnext.apply_putaway_rule(frm, frm.doc.purpose);
	},

	subcontracting_order: (frm) => {
		if (frm.doc.subcontracting_order) {
			erpnext.utils.map_current_doc({
				method: "erpnext.stock.doctype.stock_entry.services.subcontracting.get_items_from_subcontract_order",
				source_name: frm.doc.subcontracting_order,
				target: frm,
				freeze: true,
			});
		}
	},
});

frappe.ui.form.on("Stock Entry Detail", {
	items_add(frm, cdt, cdn) {
		let item = frappe.get_doc(cdt, cdn);
		if (frm.doc.purpose === "Receive from Customer") {
			const scio_row = frm.doc.items.find((row) => row.scio_detail);
			if (scio_row) {
				item.t_warehouse = scio_row.t_warehouse;
			}
		}
	},
	set_basic_rate_manually(frm, cdt, cdn) {
		let row = locals[cdt][cdn];
		frm.fields_dict.items.grid.update_docfield_property(
			"basic_rate",
			"read_only",
			row?.set_basic_rate_manually ? 0 : 1
		);
	},

	secondary_item_type(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row.bom_secondary_item) return;

		if (!row.secondary_item_type) {
			if (row.valuation_type) {
				frappe.model.set_value(cdt, cdn, { valuation_type: "", set_basic_rate_manually: 0 });
			}
			return;
		}

		if (!row.valuation_type) {
			frappe.model.set_value(cdt, cdn, "valuation_type", "Valuation Rate");
		}
	},

	valuation_type(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.secondary_item_type || row.bom_secondary_item) return;

		frappe.model.set_value(cdt, cdn, "set_basic_rate_manually", row.valuation_type === "Manual" ? 1 : 0);
	},

	qty(frm, cdt, cdn) {
		const item = locals[cdt][cdn];
		if (item.s_warehouse) {
			frm.events.set_basic_rate(frm, cdt, cdn);
			return;
		}

		item.transfer_qty = flt(item.qty) * flt(item.conversion_factor);
		frm.events.calculate_basic_amount(frm, item);
		refresh_field("items");
	},

	conversion_factor(frm, cdt, cdn) {
		frm.events.set_basic_rate(frm, cdt, cdn);
	},

	transfer_qty(frm, cdt, cdn) {
		let item = locals[cdt][cdn];
		let old_conversion_factor = item.conversion_factor;
		let conversion_factor = 1.0;
		if (flt(item.qty) && flt(item.transfer_qty)) {
			conversion_factor = flt(item.transfer_qty) / flt(item.qty);
		}

		if (old_conversion_factor !== conversion_factor) {
			item.conversion_factor = conversion_factor;
			refresh_field("conversion_factor", item.name, item.parentfield);
			frm.events.set_basic_rate(frm, cdt, cdn);
		}
	},

	s_warehouse(frm, cdt, cdn) {
		frm.events.get_warehouse_details(frm, cdt, cdn);

		// set allow_zero_valuation_rate to 0 if s_warehouse is selected.
		let item = frappe.get_doc(cdt, cdn);
		if (item.s_warehouse) {
			frappe.model.set_value(cdt, cdn, "allow_zero_valuation_rate", 0);
		}
	},

	t_warehouse(frm, cdt, cdn) {
		frm.events.get_warehouse_details(frm, cdt, cdn);
	},

	basic_rate(frm, cdt, cdn) {
		var item = locals[cdt][cdn];
		// a rate the user types stays typed, even if it matches the fetched one later
		if (flt(item.basic_rate) !== flt(item.__fetched_basic_rate)) {
			item.__fetched_basic_rate = 0;
		}
		frm.events.calculate_basic_amount(frm, item);
	},

	uom(doc, cdt, cdn) {
		var d = locals[cdt][cdn];
		if (d.uom && d.item_code) {
			return frappe.call({
				method: "erpnext.stock.doctype.stock_entry.stock_entry.get_uom_details",
				type: "GET",
				args: {
					item_code: d.item_code,
					uom: d.uom,
					qty: d.qty,
				},
				callback: function (r) {
					if (r.message) {
						frappe.model.set_value(cdt, cdn, r.message);
					}
				},
			});
		}
	},

	item_code(frm, cdt, cdn) {
		var d = locals[cdt][cdn];
		// empty the fields the new item may not set, so the previous item's values do not stick
		d.image = "";
		d.basic_rate = 0;
		frm.events.calculate_basic_amount(frm, d);

		if (d.item_code) {
			var args = {
				item_code: d.item_code,
				warehouse: cstr(d.s_warehouse) || cstr(d.t_warehouse),
				transfer_qty: d.transfer_qty,
				serial_no: d.serial_no,
				batch_no: d.batch_no,
				bom_no: d.bom_no,
				expense_account: d.expense_account,
				cost_center: d.cost_center,
				company: frm.doc.company,
				qty: d.qty,
				voucher_type: frm.doc.doctype,
				voucher_no: d.name,
				allow_zero_valuation: 1,
			};

			return frappe.call({
				type: "QUERY",
				doc: frm.doc,
				method: "get_item_details",
				args: args,
				callback: function (r) {
					if (r.message) {
						var d = locals[cdt][cdn];
						d.__fetched_basic_rate = flt(r.message.basic_rate);
						$.each(r.message, function (k, v) {
							if (v) {
								// set_value trigger barcode function and barcode set qty to 1 in stock_controller.js, to avoid this set value manually instead of set value.
								if (k != "barcode") {
									frappe.model.set_value(cdt, cdn, k, v); // qty and it's subsequent fields weren't triggered
								} else {
									d.barcode = v;
								}
							}
						});
						refresh_field("items");

						let no_batch_serial_number_value = false;
						if (d.has_serial_no || d.has_batch_no) {
							no_batch_serial_number_value = true;
						}

						if (no_batch_serial_number_value && !frappe.flags.hide_serial_batch_dialog) {
							if (!frappe.flags.dialog_set) {
								frappe.flags.dialog_set = true;
							}
							erpnext.stock.select_batch_and_serial_no(frm, d);
						} else {
							frappe.flags.dialog_set = false;
						}
					}
				},
			});
		}
	},

	expense_account(frm, cdt, cdn) {
		erpnext.utils.copy_value_in_all_rows(frm.doc, cdt, cdn, "items", "expense_account");
	},

	cost_center(frm, cdt, cdn) {
		erpnext.utils.copy_value_in_all_rows(frm.doc, cdt, cdn, "items", "cost_center");
	},

	sample_quantity(frm, cdt, cdn) {
		validate_sample_quantity(frm, cdt, cdn);
	},

	batch_no(frm, cdt, cdn) {
		let row = locals[cdt][cdn];

		if (row.batch_no) {
			frappe.model.set_value(cdt, cdn, {
				use_serial_batch_fields: 1,
				serial_and_batch_bundle: "",
			});
		}

		frm.events.set_basic_rate(frm, cdt, cdn);
		validate_sample_quantity(frm, cdt, cdn);
	},

	add_serial_batch_bundle(frm, cdt, cdn) {
		var child = locals[cdt][cdn];
		erpnext.stock.select_batch_and_serial_no(frm, child);
	},
});

var is_fetched_basic_rate = function (item) {
	return !flt(item.basic_rate) || flt(item.basic_rate) === flt(item.__fetched_basic_rate);
};

var validate_sample_quantity = function (frm, cdt, cdn) {
	var d = locals[cdt][cdn];
	if (d.sample_quantity && d.transfer_qty && frm.doc.purpose == "Material Receipt") {
		frappe.call({
			method: "erpnext.stock.doctype.stock_entry.services.manufacturing.validate_sample_quantity",
			type: "GET",
			args: {
				batch_no: d.batch_no,
				item_code: d.item_code,
				sample_quantity: d.sample_quantity,
				qty: d.transfer_qty,
				company: frm.doc.company,
			},
			callback: (r) => {
				frappe.model.set_value(cdt, cdn, "sample_quantity", r.message);
			},
		});
	}
};

// child handlers run on every parent form, the total is only on Stock Entry
const update_total_additional_costs = (frm) => {
	if (frm.doctype === "Stock Entry") {
		frm.events.calculate_total_additional_costs(frm);
	}
};

frappe.ui.form.on("Landed Cost Taxes and Charges", {
	amount: function (frm, cdt, cdn) {
		frm.events.set_base_amount(frm, cdt, cdn);
	},

	base_amount: update_total_additional_costs,
	// duplicated rows keep their amounts
	additional_costs_add: update_total_additional_costs,
	additional_costs_remove: update_total_additional_costs,
	// "Delete all rows" only fires this
	additional_costs_delete: update_total_additional_costs,

	expense_account: function (frm, cdt, cdn) {
		frm.events.set_account_currency(frm, cdt, cdn);
	},
});

erpnext.stock.StockEntry = class StockEntry extends erpnext.stock.StockController {
	setup_warehouse_query() {
		super.setup_warehouse_query();
		// the blanket warehouse query covers every Warehouse link on the form,
		// clobbering the state-aware pickers registered in setup
		set_warehouse_queries(this.frm);
		this.set_source_warehouse_query();
	}

	set_source_warehouse_query() {
		const company = this.frm.doc.company;
		this.frm.__sample_retention_warehouse = null;
		if (!company) return;

		frappe.db.get_value("Company", company, "sample_retention_warehouse", (r) => {
			if (this.frm.doc.company !== company) return;
			this.frm.__sample_retention_warehouse = r?.sample_retention_warehouse;
		});
	}

	setup() {
		var me = this;

		this.barcode_scanner = new erpnext.utils.BarcodeScanner({
			frm: this.frm,
			warehouse_field: (doc) => {
				return doc.purpose === "Material Receipt" ? "t_warehouse" : "s_warehouse";
			},
		});

		this.setup_posting_date_time_check();

		this.frm.fields_dict.bom_no.get_query = function () {
			return {
				filters: {
					docstatus: 1,
					is_active: 1,
				},
			};
		};

		this.frm.fields_dict.items.grid.get_field("item_code").get_query = function () {
			return erpnext.queries.item({ is_stock_item: 1, company: me.frm.doc.company });
		};

		this.frm.set_query("subcontracting_order", function () {
			return {
				filters: {
					docstatus: 1,
					company: me.frm.doc.company,
					status: ["not in", ["Completed", "Closed"]],
				},
			};
		});

		this.frm.set_query("uom", "items", function (doc, cdt, cdn) {
			let row = locals[cdt][cdn];

			if (!row.item_code) {
				return;
			}

			return {
				query: "erpnext.controllers.queries.get_item_uom_query",
				filters: {
					item_code: row.item_code,
				},
			};
		});

		this.frm.fields_dict.items.grid.get_field("expense_account").get_query = function () {
			if (erpnext.is_perpetual_inventory_enabled(me.frm.doc.company)) {
				return {
					filters: {
						company: me.frm.doc.company,
						is_group: 0,
					},
				};
			}
		};

		if (me.frm.doc.purchase_order) {
			this.frm.add_fetch("purchase_order", "supplier", "supplier");
		} else {
			this.frm.add_fetch("subcontracting_order", "supplier", "supplier");
			this.frm.add_fetch("subcontracting_inward_order", "customer", "customer");
		}

		frappe.dynamic_link = { doc: this.frm.doc, fieldname: "supplier", doctype: "Supplier" };
		this.frm.set_query("supplier_address", erpnext.queries.address_query);

		const operator = this.frm.doc.subcontracting_inward_order ? "in" : "not in";
		this.frm.set_query("stock_entry_type", function () {
			return {
				filters: {
					purpose: [
						operator,
						[
							"Receive from Customer",
							"Return Raw Material to Customer",
							"Subcontracting Delivery",
							"Subcontracting Return",
						],
					],
				},
			};
		});
	}

	onload_post_render() {
		super.onload_post_render();
		var me = this;
		if (me.frm.doc.__islocal && me.frm.doc.company && !me.frm.doc.amended_from) {
			me.company();
		}

		this.frm.get_field("items").grid.set_multiple_add("item_code", "qty");
	}

	refresh() {
		erpnext.toggle_naming_series(this.frm);
		this.toggle_related_fields(this.frm.doc);
		this.toggle_enable_bom();
		this.show_stock_ledger();
		this.set_fields_onload_for_line_item();
		erpnext.utils.view_serial_batch_nos(this.frm);
		if (this.frm.doc.docstatus === 1 && erpnext.is_perpetual_inventory_enabled(this.frm.doc.company)) {
			this.show_general_ledger();
		}
		erpnext.hide_company(this.frm);
		erpnext.utils.add_item(this.frm);
		erpnext.accounts.ledger_preview.show_accounting_ledger_preview(this.frm);
		erpnext.accounts.ledger_preview.show_stock_ledger_preview(this.frm);
	}

	serial_no(doc, cdt, cdn) {
		var item = frappe.get_doc(cdt, cdn);

		if (item.serial_no) {
			frappe.model.set_value(cdt, cdn, {
				use_serial_batch_fields: 1,
				serial_and_batch_bundle: "",
			});
		}

		if (item?.serial_no) {
			// Replace all occurences of comma with line feed
			item.serial_no = item.serial_no.replace(/,/g, "\n");
			item.conversion_factor = item.conversion_factor || 1;

			let valid_serial_nos = [];
			let serialnos = item.serial_no.split("\n");
			for (var i = 0; i < serialnos.length; i++) {
				if (serialnos[i] != "") {
					valid_serial_nos.push(serialnos[i]);
				}
			}
			frappe.model.set_value(
				item.doctype,
				item.name,
				"qty",
				valid_serial_nos.length / item.conversion_factor
			);
		}
	}

	set_fields_onload_for_line_item() {
		if (
			this.frm.is_new() &&
			this.frm.doc?.items &&
			cint(frappe.user_defaults?.use_serial_batch_fields) === 1
		) {
			this.frm.doc.items.forEach((item) => {
				if (!item.serial_and_batch_bundle) {
					frappe.model.set_value(item.doctype, item.name, "use_serial_batch_fields", 1);
				}
			});
		}
	}

	scan_barcode() {
		frappe.flags.dialog_set = false;
		this.barcode_scanner.process_scan();
	}

	on_submit() {
		this.clean_up();
		this.refresh_serial_batch_bundle_field();
	}

	refresh_serial_batch_bundle_field() {
		frappe.route_hooks.after_submit = (frm_obj) => {
			frm_obj.reload_doc();
		};
	}

	after_cancel() {
		this.clean_up();
	}

	company() {
		if (this.frm.doc.company) {
			var company_doc = frappe.get_doc(":Company", this.frm.doc.company);
			if (company_doc.default_letter_head) {
				this.frm.set_value("letter_head", company_doc.default_letter_head);
			}
			this.frm.trigger("toggle_display_account_head");
			this.set_source_warehouse_query();

			erpnext.accounts.dimensions.update_dimension(this.frm, this.frm.doctype);

			if (!this.frm.doc.__onload?.load_after_mapping && frappe.model.can_read("Company")) {
				this.set_default_account("cost_center", "cost_center");
			}

			this.frm.refresh_fields("items");
		}
	}

	set_default_account(company_fieldname, fieldname) {
		var me = this;

		return this.frm.call({
			method: "erpnext.accounts.utils.get_company_default",
			args: {
				fieldname: company_fieldname,
				company: this.frm.doc.company,
			},
			callback: function (r) {
				if (!r.exc) {
					$.each(me.frm.doc.items || [], function (i, d) {
						d[fieldname] = r.message;
					});
				}
			},
		});
	}

	clean_up() {
		// Clear Work Order record from locals, because it is updated via Stock Entry
		if (
			this.frm.doc.work_order &&
			[
				"Manufacture",
				"Material Transfer for Manufacture",
				"Material Consumption for Manufacture",
			].includes(this.frm.doc.purpose)
		) {
			frappe.model.remove_from_locals("Work Order", this.frm.doc.work_order);
		}

		if (this.frm.doc.pick_list) {
			frappe.model.remove_from_locals("Pick List", this.frm.doc.pick_list);
		}
	}

	fg_completed_qty() {
		if (!this.frm.doc.job_card && !this.frm.doc.pick_list) {
			this.get_items();
		}
	}

	get_items() {
		var me = this;

		if (
			this.frm.doc.work_order ||
			this.frm.doc.bom_no ||
			(this.frm.doc.purpose === "Disassemble" && this.frm.doc.source_stock_entry)
		) {
			return this.frm.call({
				doc: me.frm.doc,
				freeze: true,
				method: "get_items",
				callback: function (r) {
					if (!r.exc) refresh_field("items");
					if (me.frm.doc.bom_no) {
						attach_bom_items(me.frm.doc.bom_no);
						erpnext.accounts.dimensions.update_dimension(me.frm, me.frm.doctype);
					}
				},
			});
		}
	}

	work_order() {
		var me = this;
		this.toggle_enable_bom();
		if (!me.frm.doc.work_order || me.frm.doc.job_card) {
			return;
		}

		return frappe.call({
			method: "erpnext.stock.doctype.stock_entry.stock_entry.get_work_order_details",
			type: "GET",
			args: {
				work_order: me.frm.doc.work_order,
				company: me.frm.doc.company,
				purpose: me.frm.doc.purpose,
			},
			callback: function (r) {
				if (!r.exc) {
					$.each(
						["from_bom", "bom_no", "fg_completed_qty", "use_multi_level_bom"],
						function (i, field) {
							me.frm.set_value(field, r.message[field]);
						}
					);

					if (me.frm.doc.purpose == "Material Transfer for Manufacture" && !me.frm.doc.to_warehouse)
						me.frm.set_value("to_warehouse", r.message["wip_warehouse"]);

					if (
						me.frm.doc.purpose == "Manufacture" ||
						me.frm.doc.purpose == "Material Consumption for Manufacture"
					) {
						if (me.frm.doc.purpose == "Manufacture") {
							if (!me.frm.doc.to_warehouse)
								me.frm.set_value("to_warehouse", r.message["fg_warehouse"]);
						}
						if (!me.frm.doc.from_warehouse)
							me.frm.set_value("from_warehouse", r.message["wip_warehouse"]);
					}
					me.get_items();
				}
			},
		});
	}

	toggle_enable_bom() {
		this.frm.toggle_enable("bom_no", !!!this.frm.doc.work_order);
	}

	add_excise_button() {
		if (frappe.boot.sysdefaults.country === "India")
			this.frm.add_custom_button(
				__("Excise Invoice"),
				function () {
					var excise = frappe.model.make_new_doc_and_get_name("Journal Entry");
					excise = locals["Journal Entry"][excise];
					excise.voucher_type = "Excise Entry";
					frappe.set_route("Form", "Journal Entry", excise.name);
				},
				__("Create")
			);
	}

	items_add(doc, cdt, cdn) {
		var row = frappe.get_doc(cdt, cdn);

		if (!(row.expense_account && row.cost_center)) {
			this.frm.script_manager.copy_from_first_row("items", row, ["expense_account", "cost_center"]);
		}

		// a duplicated row keeps its own warehouses; defaults can fill stock_uom, never item_name
		if (!row.item_name) {
			if (this.frm.doc.from_warehouse) row.s_warehouse = this.frm.doc.from_warehouse;
			if (this.frm.doc.to_warehouse) row.t_warehouse = this.frm.doc.to_warehouse;
		}

		if (cint(frappe.user_defaults?.use_serial_batch_fields)) {
			frappe.model.set_value(row.doctype, row.name, "use_serial_batch_fields", 1);
		}
	}

	from_warehouse(doc) {
		this.frm.trigger("set_transit_warehouse");
		this.set_warehouse_in_children(doc.items, "s_warehouse", doc.from_warehouse);
	}

	to_warehouse(doc) {
		this.set_warehouse_in_children(doc.items, "t_warehouse", doc.to_warehouse);
	}

	set_warehouse_in_children(child_table, warehouse_field, warehouse) {
		let transaction_controller = new erpnext.TransactionController();
		transaction_controller.autofill_warehouse(child_table, warehouse_field, warehouse);
	}

	items_on_form_rendered(doc, grid_row) {
		erpnext.setup_serial_or_batch_no();
	}

	toggle_related_fields(doc) {
		this.frm.toggle_enable("from_warehouse", doc.purpose != "Material Receipt");
		this.frm.toggle_enable("to_warehouse", doc.purpose != "Material Issue");

		this.frm.fields_dict["items"].grid.set_column_disp(
			"retain_sample",
			doc.purpose == "Material Receipt"
		);
		this.frm.fields_dict["items"].grid.set_column_disp(
			"sample_quantity",
			doc.purpose == "Material Receipt"
		);

		this.frm.cscript.toggle_enable_bom();

		if (erpnext.stock.is_subcontracting_or_return_transfer(doc)) {
			doc.customer =
				doc.customer_name =
				doc.customer_address =
				doc.delivery_note_no =
				doc.sales_invoice_no =
					null;
		} else if (doc.purpose === "Receive from Customer") {
			doc.supplier = doc.supplier_name = doc.supplier_address = doc.purchase_receipt_no = null;
		} else {
			doc.customer =
				doc.customer_name =
				doc.customer_address =
				doc.delivery_note_no =
				doc.sales_invoice_no =
				doc.supplier =
				doc.supplier_name =
				doc.supplier_address =
				doc.purchase_receipt_no =
				doc.address_display =
					null;
		}
		if (doc.purpose == "Material Receipt") {
			this.frm.set_value("from_bom", 0);
		}

		// Addition costs based on purpose
		this.frm.toggle_display(
			["additional_costs", "total_additional_costs", "additional_costs_section"],
			doc.purpose != "Material Issue"
		);

		this.frm.fields_dict["items"].grid.set_column_disp(
			"additional_cost",
			doc.purpose != "Material Issue"
		);
	}

	supplier(doc) {
		erpnext.utils.get_party_details(this.frm, null, null, null);
	}
};

erpnext.stock.select_batch_and_serial_no = (frm, item) => {
	let path = "assets/erpnext/js/utils/serial_no_batch_selector.js";

	frappe.db.get_value("Item", item.item_code, ["has_batch_no", "has_serial_no"]).then((r) => {
		if (r.message && (r.message.has_batch_no || r.message.has_serial_no)) {
			item.has_serial_no = r.message.has_serial_no;
			item.has_batch_no = r.message.has_batch_no;
			item.type_of_transaction = item.s_warehouse ? "Outward" : "Inward";

			new erpnext.SerialBatchPackageSelector(frm, item, (r) => {
				if (r) {
					frappe.model.set_value(item.doctype, item.name, {
						serial_and_batch_bundle: r.name,
						use_serial_batch_fields: 0,
						basic_rate: r.avg_rate,
						qty:
							Math.abs(r.total_qty) /
							flt(item.conversion_factor || 1, precision("conversion_factor", item)),
					});
				}
			});
		}
	});
};

function attach_bom_items(bom_no) {
	if (!bom_no) {
		return;
	}

	if (check_should_not_attach_bom_items(bom_no)) return;
	frappe.db.get_doc("BOM", bom_no).then((bom) => {
		const { name, items } = bom;
		erpnext.stock.bom = { name, items: {} };
		items.forEach((item) => {
			erpnext.stock.bom.items[item.item_code] = item;
		});
	});
}

function check_should_not_attach_bom_items(bom_no) {
	return bom_no === undefined || (erpnext.stock.bom && erpnext.stock.bom.name === bom_no);
}

frappe.ui.form.set_controller("Stock Entry", erpnext.stock.StockEntry);
