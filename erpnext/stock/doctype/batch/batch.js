// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.ui.form.on("Batch", {
	setup: (frm) => {
		frm.set_query("item", () => {
			return {
				query: "erpnext.controllers.queries.item_query",
				filters: {
					is_stock_item: 1,
					has_batch_no: 1,
				},
			};
		});
	},
	refresh: (frm) => {
		frm.batch_dashboard_request_id = (frm.batch_dashboard_request_id || 0) + 1;

		if (!frm.is_new()) {
			frm.add_custom_button(__("View Ledger"), () => {
				frappe.route_options = {
					batch_no: frm.doc.name,
				};
				frappe.set_route("query-report", "Stock Ledger");
			});
			frm.trigger("add_batch_split_tree_button");
			frm.trigger("make_dashboard");

			frm.add_custom_button(__("Recalculate Batch Qty"), () => {
				frm.call({
					method: "recalculate_batch_qty",
					doc: frm.doc,
					freeze: true,
					callback: () => {
						frm.reload_doc();
					},
				});
			});
		}
	},
	add_batch_split_tree_button: (frm) => {
		if (frm.doc.parent_batch) {
			frm.trigger("show_batch_split_tree_button");
			return;
		}

		frappe.db.get_value(
			"Batch",
			{ parent_batch: frm.doc.name, reference_name: ["is", "set"] },
			"name",
			(r) => {
				if (r && r.name) {
					frm.trigger("show_batch_split_tree_button");
				}
			}
		);
	},
	show_batch_split_tree_button: (frm) => {
		frm.add_custom_button(__("Batch Split Tree"), () => {
			frappe.route_options = {
				batch: frm.doc.parent_batch || frm.doc.name,
			};
			frappe.set_route("query-report", "Batch Split Tree");
		});
	},
	item: (frm) => {
		// frappe.db.get_value('Item', {name: frm.doc.item}, 'has_expiry_date', (r) => {
		// 	frm.toggle_reqd('expiry_date', r.has_expiry_date);
		// });
		frappe.db.get_value(
			"Item",
			{ name: frm.doc.item },
			["shelf_life_in_days", "has_expiry_date"],
			(r) => {
				if (r.has_expiry_date && r.shelf_life_in_days) {
					// Calculate expiry date based on shelf_life_in_days
					frm.set_value(
						"expiry_date",
						frappe.datetime.add_days(frm.doc.manufacturing_date, r.shelf_life_in_days)
					);
				} else if (r.has_expiry_date) {
					frm.toggle_reqd("expiry_date", r.has_expiry_date);
				}
			}
		);
	},
	make_dashboard: (frm) => {
		const request_id = frm.batch_dashboard_request_id;

		if (!frm.is_new()) {
			// the server checks expiry against the site's date, not the user's
			const site_today = frappe.datetime.system_datetime().split(" ")[0];
			const expired = frm.doc.expiry_date && frm.doc.expiry_date < site_today;

			frappe.call({
				method: "erpnext.stock.doctype.batch.batch.get_batch_qty",
				type: "GET",
				args: {
					batch_no: frm.doc.name,
					item_code: frm.doc.item,
					// stock levels include expired and disabled batches but ignore POS sales, so ask only for those
					for_stock_levels: frm.doc.disabled || expired ? 1 : 0,
					consider_negative_batches: 1,
					ignore_reserved_stock: 1,
				},
				callback: (r) => {
					if (request_id !== frm.batch_dashboard_request_id) {
						return;
					}

					if (!r.message?.some((d) => d.qty != 0)) {
						frm.dashboard.add_comment(__("No stock available for this batch."), "Blue", true);
						return;
					}

					const section = frm.dashboard.add_section("", __("Stock Levels"));

					// sort by qty
					r.message.sort(function (a, b) {
						a.qty > b.qty ? 1 : -1;
					});

					const rows = $("<div></div>").appendTo(section);

					// show
					(r.message || []).forEach(function (d) {
						if (d.qty != 0) {
							const warehouse = frappe.utils.escape_html(d.warehouse);
							$(`<div class='row' style='margin-bottom: 10px;'>
								<div class='col-sm-3 small' style='padding-top: 3px;'>${warehouse}</div>
								<div class='col-sm-3 small text-right' style='padding-top: 3px;'>${d.qty}</div>
								<div class='col-sm-6'>
									<button class='btn btn-default btn-xs btn-move' style='margin-right: 7px;'
										data-qty = "${d.qty}"
										data-warehouse = "${warehouse}">
										${__("Move")}</button>
									<button class='btn btn-default btn-xs btn-split'
										data-qty = "${d.qty}"
										data-warehouse = "${warehouse}">
										${__("Split")}</button>
								</div>
							</div>`).appendTo(rows);
						}
					});

					// a disabled batch cannot be moved, and a split of an expired one is rejected
					if (frm.doc.disabled) rows.find(".btn-move").remove();
					if (frm.doc.disabled || expired) rows.find(".btn-split").remove();

					// move - ask for target warehouse and make stock entry
					rows.find(".btn-move").on("click", function () {
						const $btn = $(this);
						const fields = [
							{
								fieldname: "to_warehouse",
								label: __("To Warehouse"),
								fieldtype: "Link",
								options: "Warehouse",
							},
						];

						frappe.prompt(
							fields,
							(data) => {
								frappe.call({
									method: "erpnext.stock.doctype.stock_entry.stock_entry_utils.make_stock_entry",
									args: {
										item_code: frm.doc.item,
										batch_no: frm.doc.name,
										qty: $btn.attr("data-qty"),
										from_warehouse: $btn.attr("data-warehouse"),
										to_warehouse: data.to_warehouse,
										source_document: frm.doc.reference_name,
										reference_doctype: frm.doc.reference_doctype,
									},
									callback: (r) => {
										frappe.show_alert(
											__("Stock Entry {0} created", [
												'<a href="/app/stock-entry/' +
													r.message.name +
													'">' +
													r.message.name +
													"</a>",
											])
										);
										frm.refresh();
									},
								});
							},
							__("Select Target Warehouse"),
							__("Move")
						);
					});

					// split - ask for new qty and batch ID (optional)
					// and make stock entry via batch.batch_split
					rows.find(".btn-split").on("click", function () {
						const $btn = $(this);
						frappe.prompt(
							[
								{
									fieldname: "qty",
									label: __("New Batch Qty"),
									fieldtype: "Float",
									default: $btn.attr("data-qty"),
								},
								{
									fieldname: "new_batch_id",
									label: __("New Batch ID (Optional)"),
									fieldtype: "Data",
								},
							],
							(data) => {
								frappe
									.xcall("erpnext.stock.doctype.batch.batch.split_batch", {
										item_code: frm.doc.item,
										batch_no: frm.doc.name,
										qty: data.qty,
										warehouse: $btn.attr("data-warehouse"),
										new_batch_id: data.new_batch_id,
									})
									.then(() => frm.reload_doc());
							},
							__("Split Batch"),
							__("Split")
						);
					});

					frm.dashboard.show();
				},
			});
		}
	},
});

frappe.ui.form.on("Batch", "manufacturing_date", function (frm) {
	frappe.db.get_value("Item", { name: frm.doc.item }, ["shelf_life_in_days", "has_expiry_date"], (r) => {
		if (r.has_expiry_date && r.shelf_life_in_days) {
			// Calculate expiry date based on shelf_life_in_days
			frm.set_value(
				"expiry_date",
				frappe.datetime.add_days(frm.doc.manufacturing_date, r.shelf_life_in_days)
			);
		}
	});
});
