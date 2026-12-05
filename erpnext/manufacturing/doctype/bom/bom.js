// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.provide("erpnext.bom");

frappe.ui.form.on("BOM", {
	setup(frm) {
		frm.custom_make_buttons = {
			"Work Order": "Work Order",
			"Quality Inspection": "Quality Inspection",
		};

		frm.set_query("bom_no", "items", function () {
			return {
				filters: {
					currency: frm.doc.currency,
					company: frm.doc.company,
				},
			};
		});

		frm.set_query("workstation", "operations", function (doc, cdt, cdn) {
			let row = locals[cdt][cdn];
			let filters = {
				disabled: 0,
			};

			if (row.workstation_type) {
				filters.workstation_type = row.workstation_type;
			}

			return {
				filters: filters,
			};
		});

		frm.set_query("operation", "items", function () {
			if (!frm.doc.operations?.length) {
				frappe.throw(__("Please add Operations first."));
			}

			let operations = frm.doc.operations.map((d) => d.operation);

			return {
				filters: {
					name: ["in", operations],
				},
			};
		});

		frm.set_query("bom_no", "operations", function (doc, cdt, cdn) {
			let row = locals[cdt][cdn];
			return {
				query: "erpnext.controllers.queries.bom",
				filters: {
					currency: frm.doc.currency,
					company: frm.doc.company,
					item: row.finished_good,
					is_active: 1,
					docstatus: 1,
				},
			};
		});

		frm.set_query("source_warehouse", "items", function () {
			return {
				filters: {
					company: frm.doc.company,
				},
			};
		});

		frm.phantom_bom_filters = {
			query: "erpnext.manufacturing.doctype.bom.bom.item_query",
			filters: {
				is_stock_item: !frm.doc.is_phantom_bom,
			},
		};
		frm.set_query("item", function () {
			return frm.phantom_bom_filters;
		});

		frm.set_query("project", function () {
			return {
				filters: [["Project", "status", "not in", "Completed, Cancelled"]],
			};
		});

		frm.set_query("item_code", "items", function (doc) {
			return {
				query: "erpnext.manufacturing.doctype.bom.bom.item_query",
				filters: {
					include_item_in_manufacturing: 1,
					is_fixed_asset: 0,
				},
			};
		});

		frm.set_query("bom_no", "items", function (doc, cdt, cdn) {
			var d = locals[cdt][cdn];
			return {
				filters: {
					item: d.item_code,
					is_active: 1,
					docstatus: 1,
				},
			};
		});

		frm.events.set_company_filters(frm, "project");
		frm.events.set_company_filters(frm, "default_source_warehouse");
		frm.events.set_company_filters(frm, "default_target_warehouse");

		frm.trigger("toggle_fields_for_semi_finished_goods");
	},

	validate: function (frm) {
		if (frm.doc.fg_based_operating_cost && frm.doc.with_operations) {
			frappe.throw({
				message: __("Please check either with operations or FG Based Operating Cost."),
				title: __("Mandatory"),
			});
		}

		frm.events.set_default_last_step(frm);
	},

	set_default_last_step(frm) {
		const steps = frm.doc.operations || [];
		if (!frm.doc.track_semi_finished_goods || !steps.length) return;

		if (!steps.some((row) => row.is_final_finished_good)) {
			const makes_bom_item = steps.filter((row) => row.finished_good === frm.doc.item);
			const last_step = steps[steps.length - 1];
			if (frm.doc.skip_semi_finished_goods) {
				last_step.is_final_finished_good = 1;
			} else if (makes_bom_item.length === 1) {
				makes_bom_item[0].is_final_finished_good = 1;
			} else if (!makes_bom_item.length && !last_step.finished_good) {
				last_step.is_final_finished_good = 1;
			}
		}

		steps
			.filter((row) => row.is_final_finished_good && !row.finished_good)
			.forEach((row) => (row.finished_good = frm.doc.item));
	},

	set_company_filters: function (frm, fieldname) {
		frm.set_query(fieldname, () => {
			return {
				filters: {
					company: frm.doc.company,
				},
			};
		});
	},

	track_semi_finished_goods(frm) {
		frm.trigger("toggle_fields_for_semi_finished_goods");
	},

	skip_semi_finished_goods(frm) {
		frm.trigger("toggle_fields_for_semi_finished_goods");
	},

	toggle_fields_for_semi_finished_goods(frm) {
		let fields = [
			"finished_good",
			"finished_good_qty",
			"bom_no",
			"skip_material_transfer",
			"wip_warehouse",
			"fg_warehouse",
			"is_subcontracted",
			"is_final_finished_good",
		];

		fields.forEach((field) => {
			frm.fields_dict["operations"].grid.update_docfield_property(
				field,
				"read_only",
				!frm.doc.track_semi_finished_goods
			);

			frm.fields_dict["operations"].grid.update_docfield_property(
				field,
				"in_list_view",
				frm.doc.track_semi_finished_goods
			);

			frm.fields_dict["operations"].grid.update_docfield_property(
				field,
				"hidden",
				!frm.doc.track_semi_finished_goods
			);
		});

		frm.fields_dict["operations"].grid.reset_grid();
		frm.events.render_stage_summary(frm);
	},

	render_stage_summary(frm) {
		const wrapper = frm.get_field("stage_summary")?.$wrapper;
		if (!wrapper) return;

		wrapper.empty();
		if (!frm.doc.track_semi_finished_goods || !frm.doc.operations?.length) return;

		const can_add = !frm.is_new() && frm.doc.docstatus === 0;
		const rows = frm.doc.operations.map((row) => frm.events.get_stage_summary_row(frm, row, can_add));

		wrapper.html(`
			<div style="border:1px solid var(--border-color);border-radius:var(--border-radius-md);margin-bottom:var(--margin-lg);">
				${rows.join("")}
			</div>`);

		wrapper.find(".stage-add-materials").on("click", (event) => {
			const row = frm.doc.operations.find((d) => d.name === $(event.currentTarget).attr("data-row"));
			frm.events._prompt_for_raw_materials(frm, row);
		});
	},

	get_stage_summary_row(frm, row, can_add) {
		const escape = frappe.utils.escape_html;
		const count = (frm.doc.items || []).filter(
			(item) => item.item_code && cint(item.operation_row_id) === cint(row.idx)
		).length;

		let [color, status] = ["red", __("No raw materials")];
		if (count) {
			[color, status] = [
				"green",
				count === 1 ? __("1 raw material") : __("{0} raw materials", [count]),
			];
		} else if (row.bom_no) {
			[color, status] = ["blue", __("From BOM")];
		}

		const makes = row.finished_good ? escape(row.finished_good) : __("Output Item not set");
		const output =
			frm.doc.skip_semi_finished_goods && !row.is_final_finished_good
				? __("Cost goes to the Last Step")
				: `${__("Makes")} ${makes}`;
		const last = row.is_final_finished_good
			? ` <span class="text-muted">(${__("Last Step")})</span>`
			: "";
		const add_button =
			can_add && !count && !row.bom_no
				? `<button class="btn btn-xs btn-default stage-add-materials" data-row="${row.name}">${__(
						"Add Raw Materials"
				  )}</button>`
				: "";

		const border =
			row.idx < frm.doc.operations.length ? "border-bottom:1px solid var(--border-color);" : "";

		return `<div style="display:flex;align-items:center;gap:12px;height:40px;padding:0 12px;${border}">
			<span class="ellipsis" style="flex:2;">${row.idx}. ${escape(row.operation || "")}</span>
			<span class="ellipsis" style="flex:3;">${output}${last}</span>
			<span style="flex:2;"><span class="indicator-pill no-indicator-dot ${color}">${status}</span></span>
			<span style="flex:0 0 140px;text-align:right;white-space:nowrap;">${add_button}</span>
		</div>`;
	},

	toggle_percentage_field(frm) {
		let show = Boolean(frm.doc.set_qty_based_on_percentage);

		frm.fields_dict["items"].grid.update_docfield_property("percentage", "in_list_view", show);
		frm.fields_dict["items"].grid.update_docfield_property("percentage", "hidden", !show);
		frm.fields_dict["items"].grid.update_docfield_property("qty", "read_only", show);
		frm.fields_dict["items"].grid.reset_grid();
	},

	set_qty_based_on_percentage(frm) {
		frm.trigger("toggle_percentage_field");
		if (frm.doc.set_qty_based_on_percentage) {
			erpnext.bom.set_qty_from_percentage(frm);
		} else {
			frm.set_df_property("items", "description", "");
		}
	},

	quantity(frm) {
		erpnext.bom.set_qty_from_percentage(frm);
		erpnext.bom.calculate_op_cost(frm.doc);
		erpnext.bom.calculate_total(frm.doc);
	},

	uom(frm) {
		erpnext.bom.set_qty_from_percentage(frm);
	},

	with_operations: function (frm) {
		frm.set_df_property("fg_based_operating_cost", "hidden", frm.doc.with_operations ? 1 : 0);
		frm.trigger("toggle_fields_for_semi_finished_goods");
		if (frm.doc.routing && frm.doc.with_operations && !frm.doc.operations.length) {
			frm.trigger("routing");
		}
	},

	fg_based_operating_cost: function (frm) {
		frm.set_df_property("with_operations", "hidden", frm.doc.fg_based_operating_cost ? 1 : 0);
	},

	toggle_with_operations(frm) {
		if (cint(frappe.boot.sysdefaults.enable_operations_and_job_cards)) {
			return;
		}

		frm.toggle_enable("with_operations", frm.doc.with_operations);
		frm.set_df_property(
			"with_operations",
			"description",
			__("To use operations, enable {0} in {1}.", [
				`<b>${__("Enable Operations & Job Cards")}</b>`,
				frappe.utils.get_form_link(
					"Manufacturing Settings",
					"Manufacturing Settings",
					true,
					__("Manufacturing Settings")
				),
			])
		);
	},

	onload_post_render: function (frm) {
		frm.get_field("items").grid.set_multiple_add("item_code", "qty");
	},

	default_source_warehouse(frm) {
		if (frm.doc.default_source_warehouse) {
			frm.doc.operations.forEach((d) => {
				frappe.model.set_value(
					d.doctype,
					d.name,
					"source_warehouse",
					frm.doc.default_source_warehouse
				);
			});
		}
	},

	default_target_warehouse(frm) {
		frm.doc.operations.forEach((d) => {
			frappe.model.set_value(d.doctype, d.name, "fg_warehouse", frm.doc.default_target_warehouse);
		});
		// Valuation Rate secondary items are valued in this warehouse
		frm.doc.secondary_items.forEach((d) => {
			if (d.valuation_type === "Valuation Rate") {
				erpnext.bom.fetch_secondary_item_cost(frm.doc, d.doctype, d.name);
			}
		});
	},

	refresh(frm) {
		frm.toggle_enable("item", frm.doc.__islocal);

		frm.trigger("toggle_with_operations");
		frm.trigger("toggle_fields_for_semi_finished_goods");
		frm.trigger("toggle_percentage_field");

		frm.set_indicator_formatter("item_code", function (doc) {
			if (doc.original_item) {
				return doc.item_code != doc.original_item ? "orange" : "";
			}
			return "";
		});

		if (!frm.is_new() && frm.doc.docstatus < 2) {
			frm.add_custom_button(
				__("Update Cost"),
				function () {
					frm.events.update_cost(frm, true);
				},
				__("Actions")
			);

			frm.add_custom_button(
				__("Browse BOM"),
				function () {
					frappe.set_route("bom-browser", frm.doc.name);
				},
				__("Actions")
			);
		}

		if (!frm.is_new() && !frm.doc.docstatus == 0) {
			frm.add_custom_button(
				__("New Version"),
				function () {
					let new_bom = frappe.model.copy_doc(frm.doc);
					frappe.set_route("Form", "BOM", new_bom.name);
				},
				__("Actions")
			);
		}

		if (frm.doc.docstatus == 1 && !frm.doc.is_phantom_bom) {
			frm.add_custom_button(
				__("Work Order"),
				function () {
					frm.trigger("make_work_order");
				},
				__("Create")
			);

			if (frm.doc.has_variants) {
				frm.add_custom_button(
					__("Variant BOM"),
					function () {
						frm.trigger("make_variant_bom");
					},
					__("Create")
				);
			}

			if (frm.doc.inspection_required) {
				frm.add_custom_button(
					__("Quality Inspection"),
					function () {
						frm.trigger("make_quality_inspection");
					},
					__("Create")
				);
			}

			frm.page.set_inner_btn_group_as_primary(__("Create"));
		}

		if (frm.doc.items && frm.doc.allow_alternative_item) {
			const has_alternative = frm.doc.items.find((i) => i.allow_alternative_item === 1);
			if (frm.doc.docstatus == 0 && has_alternative) {
				frm.add_custom_button(__("Alternate Item"), () => {
					erpnext.utils.select_alternate_items({
						frm: frm,
						child_docname: "items",
						warehouse_field: "source_warehouse",
						child_doctype: "BOM Item",
						original_item_field: "original_item",
						condition: (d) => {
							if (d.allow_alternative_item) {
								return true;
							}
						},
					});
				});
			}
		}

		if (frm.doc.has_variants) {
			frm.set_intro(
				__("This is a Template BOM and will be used to make the work order for {0} of the item {1}", [
					`<a class="variants-intro">variants</a>`,
					`<a href="${frappe.utils.get_form_link("Item", frm.doc.item)}">${frappe.utils.escape_html(
						frm.doc.item
					)}</a>`,
				]),
				true
			);

			frm.$wrapper.find(".variants-intro").on("click", () => {
				frappe.set_route("List", "Item", { variant_of: frm.doc.item });
			});
		}

		frm.phantom_bom_filters.filters.is_stock_item = !frm.doc.is_phantom_bom;
		if (frm.doc.is_phantom_bom) {
			frm.phantom_bom_filters.filters.is_fixed_asset = 0;
		} else {
			delete frm.phantom_bom_filters.filters.is_fixed_asset;
		}
	},

	make_work_order(frm) {
		frm.events.setup_variant_prompt(
			frm,
			"Work Order",
			(frm, item, data, variant_items, use_multi_level_bom) => {
				frappe.call({
					method: "erpnext.manufacturing.doctype.work_order.work_order.make_work_order",
					args: {
						bom_no: frm.doc.name,
						item: item,
						qty: data.qty || 0.0,
						company: frm.doc.company,
						project: frm.doc.project,
						variant_items: variant_items,
						use_multi_level_bom: frm.doc?.track_semi_finished_goods ? 0 : use_multi_level_bom,
					},
					freeze: true,
					callback(r) {
						if (r.message) {
							let doc = frappe.model.sync(r.message)[0];
							frappe.set_route("Form", doc.doctype, doc.name);
						}
					},
				});
			}
		);
	},

	make_variant_bom(frm) {
		frm.events.setup_variant_prompt(
			frm,
			"Variant BOM",
			(frm, item, data, variant_items) => {
				frappe.call({
					method: "erpnext.manufacturing.doctype.bom.bom.make_variant_bom",
					args: {
						source_name: frm.doc.name,
						bom_no: frm.doc.name,
						item: item,
						variant_items: variant_items,
					},
					freeze: true,
					callback(r) {
						if (r.message) {
							let doc = frappe.model.sync(r.message)[0];
							frappe.set_route("Form", doc.doctype, doc.name);
						}
					},
				});
			},
			true
		);
	},

	setup_variant_prompt(frm, title, callback, skip_qty_field) {
		const fields = [];

		if (frm.doc.has_variants) {
			fields.push({
				fieldtype: "Link",
				label: __("Variant Item"),
				fieldname: "item",
				options: "Item",
				reqd: 1,
				get_query() {
					return {
						query: "erpnext.controllers.queries.item_query",
						filters: {
							variant_of: frm.doc.item,
						},
					};
				},
			});
		}

		if (!skip_qty_field) {
			fields.push({
				fieldtype: "Float",
				label: __("Qty To Manufacture"),
				fieldname: "qty",
				reqd: 1,
				default: 1,
				onchange: () => {
					if (!cur_dialog) return;
					const { quantity, items: rm } = frm.doc;
					const variant_items_map = rm.reduce((acc, item) => {
						acc[item.item_code] = item.qty;
						return acc;
					}, {});
					const mf_qty = cur_dialog.fields_list.filter((f) => f.df.fieldname === "qty")[0]?.value;
					const items = cur_dialog.fields.filter((f) => f.fieldname === "items")[0]?.data;

					if (!items) {
						return;
					}

					items.forEach((item) => {
						item.qty = (variant_items_map[item.item_code] * mf_qty) / quantity;
					});

					cur_dialog.refresh();
				},
			});

			if (!frm.doc.track_semi_finished_goods) {
				fields.push({
					fieldtype: "Check",
					label: __("Use Multi-Level BOM"),
					fieldname: "use_multi_level_bom",
					default: frm.doc?.__onload.use_multi_level_bom,
				});
			}
		}

		var has_template_rm = frm.doc.items.filter((d) => d.has_variants === 1) || [];
		if (has_template_rm && has_template_rm.length > 0) {
			fields.push({
				fieldname: "items",
				fieldtype: "Table",
				label: __("Raw Materials"),
				depends_on: "eval:!doc.use_multi_level_bom",
				fields: [
					{
						fieldname: "item_code",
						options: "Item",
						label: __("Template Item"),
						fieldtype: "Link",
						in_list_view: 1,
						reqd: 1,
						get_query() {
							return {
								filters: {
									has_variants: 1,
								},
							};
						},
					},
					{
						fieldname: "variant_item_code",
						options: "Item",
						label: __("Variant Item"),
						fieldtype: "Link",
						in_list_view: 1,
						reqd: 1,
						get_query(data) {
							if (!data.item_code) {
								frappe.throw(__("Select template item"));
							}

							return {
								query: "erpnext.controllers.queries.item_query",
								filters: {
									variant_of: data.item_code,
								},
							};
						},
						change() {
							let doc = this.doc;
							if (!doc.qty) {
								doc.qty = 1.0;
								this.grid.set_value("qty", 1.0, doc);
							}
						},
					},
					{
						fieldname: "qty",
						label: __("Quantity"),
						fieldtype: "Float",
						in_list_view: 1,
						reqd: 1,
					},
					{
						fieldname: "uom",
						label: __("UOM"),
						fieldtype: "Link",
						options: "UOM",
						in_list_view: 1,
						read_only: 1,
					},
					{
						fieldname: "source_warehouse",
						label: __("Source Warehouse"),
						fieldtype: "Link",
						options: "Warehouse",
					},
					{
						fieldname: "operation",
						label: __("Operation"),
						fieldtype: "Data",
						hidden: 1,
					},
				],
				in_place_edit: true,
				data: [],
				get_data() {
					return [];
				},
			});
		}

		let dialog = frappe.prompt(
			fields,
			(data) => {
				let item = data.item || frm.doc.item;
				let variant_items = data.items || [];
				let use_multi_level_bom = data.use_multi_level_bom || 0;

				variant_items.forEach((d) => {
					if (!d.variant_item_code && !use_multi_level_bom) {
						frappe.throw(__("Select variant item code for the template item {0}", [d.item_code]));
					}
				});

				callback(frm, item, data, variant_items, use_multi_level_bom);
			},
			__(title),
			__("Create")
		);

		has_template_rm.forEach((d) => {
			let bom_qty = dialog.fields_dict.qty?.value || 1;

			dialog.fields_dict.items.df.data.push({
				item_code: d.item_code,
				variant_item_code: "",
				qty: flt(d.qty / frm.doc.quantity) * flt(bom_qty),
				uom: d.uom,
				source_warehouse: d.source_warehouse,
				operation: d.operation,
			});
		});

		if (has_template_rm && has_template_rm.length) {
			dialog.fields_dict.items.grid.refresh();
		}
	},

	make_quality_inspection(frm) {
		frappe.model.open_mapped_doc({
			method: "erpnext.stock.doctype.quality_inspection.quality_inspection.make_quality_inspection",
			frm: frm,
		});
	},

	update_cost(frm, save_doc = false) {
		return frappe.call({
			doc: frm.doc,
			method: "update_cost",
			freeze: true,
			args: {
				update_parent: true,
				save: save_doc,
				from_child_bom: false,
			},
			callback(r) {
				refresh_field("items");
				if (!r.exc) frm.refresh_fields();
			},
		});
	},

	rm_cost_as_per(frm) {
		if (["Valuation Rate", "Last Purchase Rate"].includes(frm.doc.rm_cost_as_per)) {
			frm.set_value("plc_conversion_rate", 1.0);
		}
	},

	routing(frm) {
		// Refetch operations whenever the routing is (re)selected, so that
		// changing the routing - e.g. on a new BOM version copied from another
		// BOM - replaces the operations with those of the newly selected routing
		// instead of keeping the old ones.
		if (frm.doc.routing && frm.doc.with_operations) {
			frappe.call({
				doc: frm.doc,
				method: "get_routing",
				freeze: true,
				callback(r) {
					if (!r.exc) {
						frm.refresh_fields();
						erpnext.bom.calculate_op_cost(frm.doc);
						erpnext.bom.calculate_total(frm.doc);
					}
				},
			});
		}
	},

	process_loss_percentage(frm) {
		let qty = 0.0;
		if (frm.doc.process_loss_percentage) {
			qty = (frm.doc.quantity * frm.doc.process_loss_percentage) / 100;
		}

		frm.set_value("process_loss_qty", qty);
	},

	is_phantom_bom(frm) {
		frm.doc.item = "";
		frm.doc.uom = "";
		frm.doc.quantity = 1;
		frm.doc.items = undefined;
		frm.refresh();
	},
});

frappe.ui.form.on("BOM Operation", {
	finished_good(frm, cdt, cdn) {
		let row = locals[cdt][cdn];
		frappe.model.set_value(
			row.doctype,
			row.name,
			"is_final_finished_good",
			row.finished_good === frm.doc.item
		);
	},

	is_final_finished_good(frm) {
		frm.events.render_stage_summary(frm);
	},

	operations_add(frm) {
		frm.events.render_stage_summary(frm);
	},

	operations_remove(frm) {
		frm.events.render_stage_summary(frm);
	},

	async bom_no(frm, cdt, cdn) {
		let row = locals[cdt][cdn];
		if (!row.bom_no) return;

		if (!row.finished_good) {
			const { message } = await frappe.db.get_value("BOM", row.bom_no, "item");
			await frappe.model.set_value(cdt, cdn, "finished_good", message?.item);
		}

		frappe.call({
			method: "add_materials_from_bom",
			doc: frm.doc,
			args: {
				finished_good: row.finished_good,
				bom_no: row.bom_no,
				operation_row_id: row.idx,
				qty: row.finished_good_qty,
				replace: 1,
			},
			callback() {
				refresh_field("items");
				frm.events.render_stage_summary(frm);
			},
		});
	},
});

erpnext.bom.BomController = class BomController extends erpnext.TransactionController {
	conversion_rate(doc) {
		if (this.frm.doc.currency === this.get_company_currency()) {
			this.frm.set_value("conversion_rate", 1.0);
		} else {
			erpnext.bom.update_cost(doc);
		}
	}

	item_code(doc, cdt, cdn) {
		let secondary_items = false;
		var child = locals[cdt][cdn];
		if (child.doctype == "BOM Secondary Item") {
			secondary_items = true;
		}

		if (child.bom_no) {
			child.bom_no = "";
		}

		// the previous item's UOM does not apply to the new item
		child.uom = "";
		child.conversion_factor = 0;
		child.stock_qty = 0;

		if (doc.item == child.item_code) {
			child.do_not_explode = 1;
		}

		// percentage quantities are in the row's UOM, which the new item resets
		Promise.resolve(get_bom_material_detail(doc, cdt, cdn, secondary_items)).then(() =>
			erpnext.bom.set_qty_from_percentage(this.frm)
		);
	}

	buying_price_list() {
		const doc = this.frm.doc;

		if (doc.rm_cost_as_per !== "Price List" && doc.buying_price_list) {
			this.frm.set_value("buying_price_list", "");
			return;
		}

		if (doc.buying_price_list) {
			this.apply_price_list();
		}
	}

	plc_conversion_rate() {
		if (!this.in_apply_price_list && this.frm.doc.rm_cost_as_per === "Price List") {
			this.apply_price_list(null, true);
		}
	}

	conversion_factor(doc, cdt, cdn) {
		if (frappe.meta.get_docfield(cdt, "stock_qty", cdn)) {
			var item = frappe.get_doc(cdt, cdn);
			frappe.model.round_floats_in(item, ["qty", "conversion_factor"]);
			item.stock_qty = flt(item.qty * item.conversion_factor, precision("stock_qty", item));
			refresh_field("stock_qty", item.name, item.parentfield);
			this.toggle_conversion_factor(item);
			this.frm.events.update_cost(this.frm);
		}
	}

	hour_rate(doc) {
		erpnext.bom.calculate_op_cost(doc);
		erpnext.bom.calculate_total(doc);
	}

	time_in_mins(doc) {
		this.hour_rate(doc);
	}

	batch_size(doc) {
		this.hour_rate(doc);
	}

	set_cost_based_on_bom_qty(doc) {
		this.hour_rate(doc);
	}

	fixed_time(doc) {
		this.hour_rate(doc);
	}

	bom_no(doc, cdt, cdn) {
		get_bom_material_detail(doc, cdt, cdn, false);
	}

	is_default(doc) {
		if (doc.is_default) this.frm.set_value("is_active", 1);
	}

	qty(doc) {
		erpnext.bom.calculate_rm_cost(doc);
		erpnext.bom.calculate_total(doc);
	}

	rate(doc, cdt, cdn) {
		let d = locals[cdt][cdn];

		if (d.bom_no) {
			frappe.msgprint(__("You cannot change the rate if BOM is mentioned against any Item."));
			get_bom_material_detail(doc, cdt, cdn, false);
		} else {
			erpnext.bom.calculate_rm_cost(doc);
			erpnext.bom.calculate_total(doc);
		}
	}

	validate(doc) {
		erpnext.bom.update_cost(doc);
	}
};

frappe.ui.form.set_controller("BOM", erpnext.bom.BomController);

var get_bom_material_detail = function (doc, cdt, cdn, secondary_items) {
	if (!doc.company) {
		frappe.throw({ message: __("Please select a Company first."), title: __("Mandatory") });
	}

	var d = locals[cdt][cdn];
	if (d.item_code) {
		return frappe.call({
			doc: doc,
			method: "get_bom_material_detail",
			args: {
				company: doc.company,
				item_code: d.item_code,
				bom_no: d.bom_no != null ? d.bom_no : "",
				qty: d.qty,
				stock_qty: d.stock_qty,
				include_item_in_manufacturing: d.include_item_in_manufacturing,
				uom: d.uom,
				stock_uom: d.stock_uom,
				conversion_factor: d.conversion_factor,
				sourced_by_supplier: d.sourced_by_supplier,
				do_not_explode: d.do_not_explode,
				set_rate_of_sub_assembly_item_based_on_bom: d.set_rate_of_sub_assembly_item_based_on_bom,
				source_warehouse: d.source_warehouse || doc.default_source_warehouse,
				fetch_rate: !secondary_items,
			},
			callback: function (r) {
				$.extend(d, r.message);
				refresh_field("items");
				refresh_field("secondary_items");

				doc = locals[doc.doctype][doc.name];
				erpnext.bom.calculate_rm_cost(doc);
				erpnext.bom.calculate_total(doc);

				if (secondary_items && d.valuation_type === "Valuation Rate") {
					erpnext.bom.fetch_secondary_item_cost(doc, cdt, cdn);
				}
			},
			freeze: true,
		});
	}
};

erpnext.bom.update_cost = function (doc) {
	erpnext.bom.calculate_op_cost(doc);
	erpnext.bom.calculate_rm_cost(doc);
	erpnext.bom.calculate_total(doc);
};

erpnext.bom.calculate_op_cost = function (doc) {
	doc.operating_cost = 0.0;
	doc.base_operating_cost = 0.0;

	if (doc.with_operations) {
		doc.operations.forEach((item) => {
			let operating_cost = (flt(item.hour_rate) * flt(item.time_in_mins)) / 60;
			let base_operating_cost = operating_cost * flt(doc.conversion_rate);
			let cost_per_unit = operating_cost / (flt(item.batch_size) || 1);
			let base_cost_per_unit = base_operating_cost / (flt(item.batch_size) || 1);
			frappe.model.set_value("BOM Operation", item.name, {
				operating_cost: flt(operating_cost, precision("operating_cost", item)),
				base_operating_cost: flt(base_operating_cost, precision("base_operating_cost", item)),
				cost_per_unit: cost_per_unit,
				base_cost_per_unit: base_cost_per_unit,
			});

			// as is_costed_per_batch in services/costing.py
			const batch_based = doc.__onload?.batch_based_operations?.includes(item.operation);
			if (!item.fixed_time && (item.set_cost_based_on_bom_qty || batch_based)) {
				operating_cost = cost_per_unit * flt(doc.quantity);
				base_operating_cost = base_cost_per_unit * flt(doc.quantity);
			}
			doc.operating_cost += operating_cost;
			doc.base_operating_cost += base_operating_cost;
		});
	} else if (doc.fg_based_operating_cost) {
		let total_operating_cost = doc.quantity * flt(doc.operating_cost_per_bom_quantity);
		doc.operating_cost = total_operating_cost;
		doc.base_operating_cost = flt(total_operating_cost * doc.conversion_rate, 2);
	}
	refresh_field(["operating_cost", "base_operating_cost"]);
};

// rm : raw material
erpnext.bom.calculate_rm_cost = function (doc) {
	var rm = doc.items || [];
	var total_rm_cost = 0;
	var base_total_rm_cost = 0;
	for (var i = 0; i < rm.length; i++) {
		var amount = flt(rm[i].rate) * flt(rm[i].qty);
		var base_amount = amount * flt(doc.conversion_rate);

		frappe.model.set_value(
			"BOM Item",
			rm[i].name,
			"base_rate",
			flt(rm[i].rate) * flt(doc.conversion_rate)
		);
		frappe.model.set_value("BOM Item", rm[i].name, "amount", amount);
		frappe.model.set_value("BOM Item", rm[i].name, "base_amount", base_amount);
		frappe.model.set_value(
			"BOM Item",
			rm[i].name,
			"qty_consumed_per_unit",
			flt(rm[i].stock_qty) / flt(doc.quantity)
		);

		total_rm_cost += amount;
		base_total_rm_cost += base_amount;
	}
	frappe.model.set_value(doc.doctype, doc.name, "raw_material_cost", total_rm_cost);
	frappe.model.set_value(doc.doctype, doc.name, "base_raw_material_cost", base_total_rm_cost);
};

// Valuation Rate and Manual rows keep their cost; % of Component Cost rows split the rest
erpnext.bom.calculate_secondary_items_cost = function (doc) {
	const rows = doc.secondary_items || [];
	const cost_precision = precision("raw_material_cost", doc);
	const has_own_cost = (row) => ["Valuation Rate", "Manual"].includes(row.valuation_type);
	const own_cost = rows
		.filter(has_own_cost)
		.reduce((total, row) => total + flt(row.cost, cost_precision), 0);
	const allocation_basis = flt(doc.raw_material_cost) - own_cost;

	let total = 0;
	let base_total = 0;
	rows.forEach((row) => {
		row.cost = has_own_cost(row)
			? flt(row.cost, cost_precision)
			: flt((allocation_basis * flt(row.cost_allocation_per)) / 100, cost_precision);
		row.base_cost = flt(row.cost * flt(doc.conversion_rate), cost_precision);
		total += row.cost;
		base_total += row.base_cost;
	});

	doc.secondary_items_cost = total;
	doc.base_secondary_items_cost = base_total;
	refresh_field(["secondary_items", "secondary_items_cost", "base_secondary_items_cost"]);
};

// Calculate Total Cost
erpnext.bom.calculate_total = function (doc) {
	erpnext.bom.calculate_secondary_items_cost(doc);
	var total_cost = flt(doc.operating_cost) + flt(doc.raw_material_cost) - flt(doc.secondary_items_cost);
	var base_total_cost =
		flt(doc.base_operating_cost) + flt(doc.base_raw_material_cost) - flt(doc.base_secondary_items_cost);

	frappe.model.set_value(doc.doctype, doc.name, "total_cost", total_cost);
	frappe.model.set_value(doc.doctype, doc.name, "base_total_cost", base_total_cost);
};

frappe.ui.form.on("BOM Operation", "operation", function (frm, cdt, cdn) {
	var d = locals[cdt][cdn];

	if (!d.operation) return;

	frappe.call({
		method: "frappe.client.get",
		args: {
			doctype: "Operation",
			name: d.operation,
		},
		callback: function (data) {
			if (data.message.description) {
				frappe.model.set_value(d.doctype, d.name, "description", data.message.description);
			}
			if (data.message.workstation) {
				frappe.model.set_value(d.doctype, d.name, "workstation", data.message.workstation);
			}
		},
	});
});

frappe.ui.form.on("BOM Operation", "workstation", function (frm, cdt, cdn) {
	var d = locals[cdt][cdn];
	if (!d.workstation) return;
	frappe.call({
		method: "frappe.client.get",
		args: {
			doctype: "Workstation",
			name: d.workstation,
		},
		callback: function (data) {
			frappe.model.set_value(d.doctype, d.name, "base_hour_rate", data.message.hour_rate);
			frappe.model.set_value(
				d.doctype,
				d.name,
				"hour_rate",
				flt(flt(data.message.hour_rate) / flt(frm.doc.conversion_rate)),
				2
			);

			erpnext.bom.calculate_op_cost(frm.doc);
			erpnext.bom.calculate_total(frm.doc);
		},
	});
});

frappe.ui.form.on("BOM Operation", "workstation_type", function (frm, cdt, cdn) {
	var d = locals[cdt][cdn];
	if (!d.workstation_type) return;

	if (d.workstation) {
		frappe.model.set_value(cdt, cdn, "workstation", "");
	}

	frappe.call({
		method: "frappe.client.get",
		args: {
			doctype: "Workstation Type",
			name: d.workstation_type,
		},
		callback: function (data) {
			frappe.model.set_value(d.doctype, d.name, "base_hour_rate", data.message.hour_rate);
			frappe.model.set_value(
				d.doctype,
				d.name,
				"hour_rate",
				flt(flt(data.message.hour_rate) / flt(frm.doc.conversion_rate)),
				2
			);

			erpnext.bom.calculate_op_cost(frm.doc);
			erpnext.bom.calculate_total(frm.doc);
		},
	});
});

// Live preview of the percentage-based quantities. Mirrors BOM.set_qty_from_percentage on the
// server, which stays the source of truth and re-runs on save; this only fills in the derived
// values as the user types so they don't have to save to see them.
erpnext.bom.set_qty_from_percentage = function (frm) {
	if (!frm.doc.set_qty_based_on_percentage || frm._setting_qty_from_percentage) return;

	const rows = frm.doc.items || [];
	if (!rows.length) return;

	frm._setting_qty_from_percentage = true;
	try {
		// A single Balance Item absorbs whatever percentage the other rows leave.
		const balance_row = rows.find((row) => row.is_balance_item);
		if (balance_row) {
			const others_total = rows
				.filter((row) => !row.is_balance_item)
				.reduce((total, row) => total + flt(row.percentage), 0);
			balance_row.percentage = Math.max(flt(100 - others_total), 0);
			refresh_field("percentage", balance_row.name, balance_row.parentfield);
		}

		// qty = percentage / 100 * BOM quantity * UOM conversion factor. Set the derived values
		// directly (like the stock_qty handler) and recompute cost once at the end -- routing each
		// row through set_value would recalculate the whole raw-material cost on every row.
		rows.forEach((row) => {
			const factor = erpnext.bom.get_percentage_uom_factor(frm, row);
			if (factor === undefined) return; // factor is being fetched; recompute in the callback
			row.qty = flt(
				(flt(row.percentage) / 100) * flt(frm.doc.quantity) * factor,
				precision("qty", row)
			);
			row.stock_qty = flt(row.qty) * flt(row.conversion_factor) || flt(row.qty);
			refresh_field("qty", row.name, row.parentfield);
			refresh_field("stock_qty", row.name, row.parentfield);
		});

		erpnext.bom.calculate_rm_cost(frm.doc);
		erpnext.bom.calculate_total(frm.doc);
		erpnext.bom.show_percentage_total(frm, rows);
	} finally {
		frm._setting_qty_from_percentage = false;
	}
};

// Conversion factor from the BOM's UOM to the component's UOM. 1 when they match; otherwise
// fetched once from the server and cached on the form so typing stays responsive.
erpnext.bom.get_percentage_uom_factor = function (frm, row) {
	const from_uom = frm.doc.uom;
	const to_uom = row.uom;
	if (!from_uom || !to_uom || from_uom === to_uom) return 1;

	frm._uom_factor_cache = frm._uom_factor_cache || {};
	const key = `${from_uom}::${to_uom}`;
	if (key in frm._uom_factor_cache) return frm._uom_factor_cache[key];

	frm._uom_factor_cache[key] = undefined; // mark in-flight so we only fetch once
	frappe.call({
		method: "erpnext.stock.doctype.item.item.get_uom_conv_factor",
		type: "GET",
		args: { uom: from_uom, stock_uom: to_uom },
		callback(r) {
			frm._uom_factor_cache[key] = flt(r.message);
			erpnext.bom.set_qty_from_percentage(frm);
		},
		error() {
			delete frm._uom_factor_cache[key]; // let the next edit retry the fetch
		},
	});
	return undefined;
};

erpnext.bom.show_percentage_total = function (frm, rows) {
	// Mirror the server's balance-item validation so the hint never shows a state that would be
	// rejected on save (e.g. a Balance Item with no positive percentage left for it).
	const balance_rows = rows.filter((row) => row.is_balance_item);
	const non_balance_total = rows
		.filter((row) => !row.is_balance_item)
		.reduce((sum, row) => sum + flt(row.percentage), 0);

	let message;
	if (balance_rows.length > 1) {
		message = __("Only one component can be marked as Balance Item.");
	} else if (balance_rows.length === 1) {
		message =
			flt(100 - non_balance_total) > 0
				? __("Components total 100%.")
				: __(
						"The other components already total {0}%, so no percentage remains for the Balance Item.",
						[format_number(non_balance_total)]
				  );
	} else {
		message =
			Math.abs(non_balance_total - 100) <= 0.0001
				? __("Components total 100%.")
				: __("Components total {0}%. Mark a Balance Item or adjust the percentages to reach 100%.", [
						format_number(non_balance_total),
				  ]);
	}
	frm.set_df_property("items", "description", message);
};

frappe.ui.form.on("BOM Item", {
	do_not_explode: function (frm, cdt, cdn) {
		get_bom_material_detail(frm.doc, cdt, cdn, false);
	},
	source_warehouse: function (frm, cdt, cdn) {
		get_bom_material_detail(frm.doc, cdt, cdn, false);
	},
	set_rate_of_sub_assembly_item_based_on_bom: function (frm, cdt, cdn) {
		get_bom_material_detail(frm.doc, cdt, cdn, false);
	},
	percentage(frm) {
		erpnext.bom.set_qty_from_percentage(frm);
	},
	is_balance_item(frm) {
		erpnext.bom.set_qty_from_percentage(frm);
	},
	uom(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.item_code || !row.uom) {
			erpnext.bom.set_qty_from_percentage(frm);
			return;
		}
		// The new UOM has its own conversion factor -- refresh it (and the rate/amount that depend
		// on it) BEFORE deriving the percentage quantity, otherwise stock_qty would be computed from
		// the previous UOM's factor and saved as a stale value.
		const requested_item = row.item_code;
		const requested_uom = row.uom;
		frappe.call({
			method: "erpnext.stock.get_item_details.get_conversion_factor",
			type: "GET",
			args: { item_code: requested_item, uom: requested_uom },
			callback(r) {
				if (r.exc) return;
				// Two quick UOM changes can resolve out of order; ignore a response whose row has
				// since moved to a different item or UOM so a stale factor isn't applied.
				const current = locals[cdt][cdn];
				if (!current || current.item_code !== requested_item || current.uom !== requested_uom) {
					return;
				}
				frappe.model
					.set_value(cdt, cdn, "conversion_factor", flt(r.message.conversion_factor))
					.then(() => {
						// get_bom_material_detail echoes back the quantity it was sent, so its response
						// overwrites the row's qty. Derive the percentage quantity AFTER that response is
						// applied, otherwise the freshly computed qty would be reverted to the old one.
						const refresh = get_bom_material_detail(frm.doc, cdt, cdn, false);
						Promise.resolve(refresh).then(() => erpnext.bom.set_qty_from_percentage(frm));
					});
			},
		});
	},
	items_add(frm) {
		erpnext.bom.set_qty_from_percentage(frm);
	},
});

frappe.ui.form.on("BOM Item", "qty", function (frm, cdt, cdn) {
	var d = locals[cdt][cdn];
	d.stock_qty = d.qty * d.conversion_factor;
	refresh_field("stock_qty", d.name, d.parentfield);
});

frappe.ui.form.on("BOM Item", "item_code", function (frm, cdt, cdn) {
	var d = locals[cdt][cdn];
	frappe.db.get_value("Item", { name: d.item_code }, "allow_alternative_item", (r) => {
		d.allow_alternative_item = r.allow_alternative_item;
	});
	refresh_field("allow_alternative_item", d.name, d.parentfield);
});

frappe.ui.form.on("BOM Item", "sourced_by_supplier", function (frm, cdt, cdn) {
	var d = locals[cdt][cdn];
	if (d.sourced_by_supplier) {
		d.rate = 0;
		refresh_field("rate", d.name, d.parentfield);
	} else {
		get_bom_material_detail(frm.doc, cdt, cdn, false);
	}
});

frappe.ui.form.on("BOM Item", "rate", function (frm, cdt, cdn) {
	var d = locals[cdt][cdn];
	if (d.sourced_by_supplier) {
		d.rate = 0;
		refresh_field("rate", d.name, d.parentfield);
	}
});

frappe.ui.form.on("BOM Operation", "operations_remove", function (frm) {
	erpnext.bom.calculate_op_cost(frm.doc);
	erpnext.bom.calculate_total(frm.doc);
});

frappe.ui.form.on("BOM Item", "items_remove", function (frm) {
	erpnext.bom.calculate_rm_cost(frm.doc);
	erpnext.bom.calculate_total(frm.doc);
	erpnext.bom.set_qty_from_percentage(frm);
	frm.events.render_stage_summary(frm);
});

frappe.tour["BOM"] = [
	{
		fieldname: "item",
		title: "Item",
		description: __(
			"Select the Item to be manufactured. The Item name, UoM, Company, and Currency will be fetched automatically."
		),
	},
	{
		fieldname: "quantity",
		title: "Quantity",
		description: __(
			"Enter the quantity of the Item that will be manufactured from this Bill of Materials."
		),
	},
	{
		fieldname: "with_operations",
		title: "With Operations",
		description: __("To add Operations tick the 'With Operations' checkbox."),
	},
	{
		fieldname: "items",
		title: "Raw Materials",
		description: __("Select the raw materials (Items) required to manufacture the Item"),
	},
];

frappe.ui.form.on("BOM Secondary Item", {
	valuation_type(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row.valuation_type !== "% of Component Cost") {
			frappe.model.set_value(cdt, cdn, "cost_allocation_per", 0);
		}
		if (row.valuation_type === "Valuation Rate") {
			erpnext.bom.fetch_secondary_item_cost(frm.doc, cdt, cdn);
		} else if (row.valuation_type !== "Manual") {
			frappe.model.set_value(cdt, cdn, { cost: 0, base_cost: 0 });
		}
	},
	process_loss_per(frm, cdt, cdn) {
		if (locals[cdt][cdn].valuation_type === "Valuation Rate") {
			erpnext.bom.fetch_secondary_item_cost(frm.doc, cdt, cdn);
		}
	},
});

erpnext.bom.fetch_secondary_item_cost = function (doc, cdt, cdn) {
	const args = {
		item_code: locals[cdt][cdn].item_code,
		company: doc.company,
		warehouse: doc.default_target_warehouse || "",
	};
	if (!args.item_code) return;

	// not a doc method: its reply syncs back the row as sent, undoing later edits
	frappe.call({
		method: "erpnext.manufacturing.doctype.bom.bom.get_secondary_item_valuation_rate",
		args: args,
		callback(r) {
			const row = locals[cdt][cdn];
			doc = locals[doc.doctype][doc.name];
			// the form may have been reloaded meanwhile
			if (!doc || !row || row.valuation_type !== "Valuation Rate") return;

			// the item, company or warehouse changed while the rate was being fetched
			if (
				row.item_code !== args.item_code ||
				doc.company !== args.company ||
				(doc.default_target_warehouse || "") !== args.warehouse
			) {
				erpnext.bom.fetch_secondary_item_cost(doc, cdt, cdn);
				return;
			}

			const loss_qty = Math.min(
				flt(
					(flt(row.stock_qty) * flt(row.process_loss_per)) / 100,
					precision("process_loss_qty", row)
				),
				flt(row.stock_qty)
			);
			const produced_qty = flt(row.stock_qty) - loss_qty;
			const conversion_rate = flt(doc.conversion_rate || 1);
			const cost = (flt(r.message) / conversion_rate) * produced_qty;
			frappe.model
				.set_value(cdt, cdn, {
					cost: cost,
					base_cost: cost * conversion_rate,
				})
				.then(() => erpnext.bom.calculate_total(doc));
		},
	});
};

function trigger_process_loss_qty_prompt(frm, cdt, cdn, item_code) {
	frappe.prompt(
		{
			fieldname: "percent",
			fieldtype: "Percent",
			label: __("% Finished Item Quantity"),
			description:
				__("Set quantity of process loss item:") +
				` ${item_code} ` +
				__("as a percentage of finished item quantity"),
		},
		(data) => {
			const row = locals[cdt][cdn];
			row.stock_qty = (frm.doc.quantity * data.percent) / 100;
			row.qty = row.stock_qty / (row.conversion_factor || 1);
			refresh_field("secondary_items");
		},
		__("Set Process Loss Item Quantity"),
		__("Set Quantity")
	);
}

frappe.ui.form.on("BOM Operation", {
	add_raw_materials(frm, cdt, cdn) {
		let row = locals[cdt][cdn];
		frm.events._prompt_for_raw_materials(frm, row);
	},
});

frappe.ui.form.on("BOM", {
	_prompt_for_raw_materials(frm, row) {
		let fields = frm.events.get_fields_for_prompt(frm, row);
		frm._bom_rm_dialog = new frappe.ui.Dialog({
			title: __("Add Raw Materials"),
			fields: fields,
			primary_action_label: __("Add"),
			primary_action: (values) => {
				if (values) {
					frm.events._add_raw_materials(frm, values);
					frm._bom_rm_dialog.hide();
				}
			},
		});

		let items = frm.doc.items.filter((item) => cint(item.operation_row_id) === cint(row.idx));
		if (items?.length) {
			items.forEach((item) => {
				frm._bom_rm_dialog.fields_dict.items.df.data.push({
					item_code: item.item_code,
					qty: item.qty,
					name: item.name,
				});
			});

			frm._bom_rm_dialog.fields_dict.items.grid.refresh();
		}

		frm._bom_rm_dialog.show();
	},

	get_fields_for_prompt(frm, row) {
		return [
			{
				label: __("Raw Materials"),
				fieldname: "items",
				fieldtype: "Table",
				data: [],
				reqd: 1,
				fields: [
					{
						label: __("Item"),
						fieldname: "item_code",
						fieldtype: "Link",
						options: "Item",
						reqd: 1,
						in_list_view: 1,
						change() {
							let doc = this.doc;
							doc.qty = 1.0;
							this.grid.set_value("qty", 1.0, doc);
						},
					},
					{
						label: __("Qty"),
						fieldname: "qty",
						default: 1.0,
						fieldtype: "Float",
						reqd: 1,
						in_list_view: 1,
					},
				],
			},
			{
				fieldname: "operation_row_id",
				fieldtype: "Data",
				hidden: 1,
				default: row.idx,
			},
		];
	},

	_add_raw_materials(frm, values) {
		frm.call({
			method: "add_raw_materials",
			doc: frm.doc,
			args: {
				operation_row_id: values.operation_row_id,
				items: values.items,
			},
		}).then(() => frm.events.render_stage_summary(frm));
	},
});
