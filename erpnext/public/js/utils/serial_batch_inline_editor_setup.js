frappe.provide("erpnext.stock");

erpnext.stock.SBIE_DOCTYPES = [
	{ parent: "Purchase Receipt", child: "Purchase Receipt Item", table: "items" },
	{ parent: "Purchase Invoice", child: "Purchase Invoice Item", table: "items" },
	{ parent: "Sales Invoice", child: "Sales Invoice Item", table: "items" },
	{ parent: "Sales Invoice", child: "Packed Item", table: "packed_items" },
	{ parent: "POS Invoice", child: "POS Invoice Item", table: "items" },
	{ parent: "POS Invoice", child: "Packed Item", table: "packed_items" },
	{ parent: "Delivery Note", child: "Delivery Note Item", table: "items" },
	{ parent: "Delivery Note", child: "Packed Item", table: "packed_items" },
	{ parent: "Stock Entry", child: "Stock Entry Detail", table: "items" },
	{ parent: "Stock Reconciliation", child: "Stock Reconciliation Item", table: "items" },
	{ parent: "Subcontracting Receipt", child: "Subcontracting Receipt Item", table: "items" },
	{
		parent: "Subcontracting Receipt",
		child: "Subcontracting Receipt Supplied Item",
		table: "supplied_items",
		qty_field: "consumed_qty",
		item_field: "rm_item_code",
		parent_warehouse_field: "supplier_warehouse",
	},
	{ parent: "Pick List", child: "Pick List Item", table: "locations" },
	{
		parent: "Asset Capitalization",
		child: "Asset Capitalization Stock Item",
		table: "stock_items",
		qty_field: "stock_qty",
	},
	{
		parent: "Asset Repair",
		child: "Asset Repair Consumed Item",
		table: "stock_items",
		qty_field: "consumed_quantity",
	},
];

erpnext.stock.get_sbie_config = function (doctype, child_doctype) {
	return erpnext.stock.SBIE_DOCTYPES.find((d) => d.parent === doctype && d.child === child_doctype);
};

erpnext.stock.get_sbie_row = function (frm, cdn) {
	for (let config of erpnext.stock.SBIE_DOCTYPES) {
		if (config.parent !== frm.doc.doctype) continue;

		let row = (frm.doc[config.table] || []).find((d) => d.name === cdn);
		if (row) return { row, config };
	}

	return {};
};

// bundle qty is in the stock UOM; qty fields of rows that also have a stock qty are in the row's UOM
erpnext.stock.get_sbie_stock_qty_field = function (row, qty_field) {
	if (["qty", "rejected_qty"].includes(qty_field)) {
		return ["stock_qty", "transfer_qty"].find((field) => frappe.meta.has_field(row.doctype, field));
	}
};

erpnext.stock.get_sbie_stock_qty_precision = function (row, qty_field) {
	return precision(erpnext.stock.get_sbie_stock_qty_field(row, qty_field) || qty_field, row);
};

erpnext.stock.get_sbie_conversion_factor = function (row, qty_field) {
	return erpnext.stock.get_sbie_stock_qty_field(row, qty_field) ? flt(row.conversion_factor) || 1 : 1;
};

// Bundle totals are positive; return rows store negative qty, except Stock Entry rows.
erpnext.stock.get_sbie_row_qty = function (doc, row, qty_field, stock_qty) {
	const conversion_factor = erpnext.stock.get_sbie_conversion_factor(row, qty_field);
	const stock_precision = erpnext.stock.get_sbie_stock_qty_precision(row, qty_field);
	const row_qty = Math.abs(flt(row[qty_field]));

	// keep a row qty that already matches, as dividing back by a fractional factor can drift
	const qty =
		flt(row_qty * conversion_factor, stock_precision) === flt(stock_qty, stock_precision)
			? row_qty
			: flt(stock_qty / conversion_factor, precision(qty_field, row));

	return doc.is_return && doc.doctype !== "Stock Entry" && qty ? -Math.abs(qty) : qty;
};

erpnext.stock.get_sbie_pending_map = function (frm) {
	let store = (frm._sbie_pending = frm._sbie_pending || {});
	return (store[frm.doc.name] = store[frm.doc.name] || {});
};

erpnext.stock.flush_serial_batch_pending = async function (frm) {
	let pending_map = erpnext.stock.get_sbie_pending_map(frm);

	for (let key of Object.keys(pending_map)) {
		let p = pending_map[key];
		let has_changes =
			p.delete_all || p.new_entries.length || p.deleted.length || Object.keys(p.updates).length;
		if (!has_changes) {
			delete pending_map[key];
			continue;
		}

		let [cdn, is_rejected] = key.split("::");
		let { row, config } = erpnext.stock.get_sbie_row(frm, cdn);
		if (!row) {
			delete pending_map[key];
			continue;
		}

		let bundle_field = cint(is_rejected) ? "rejected_serial_and_batch_bundle" : "serial_and_batch_bundle";
		if (p.delete_all && !row[bundle_field] && !p.new_entries.length) {
			delete pending_map[key];
			continue;
		}

		let entries = p.new_entries
			.filter((d) => !d.from_csv && !d.serial_number && !d.batch_number)
			.concat(
				Object.keys(p.updates).map((name) => {
					let update = { name: name };
					if (p.updates[name].qty != null) update.qty = p.updates[name].qty;
					if (p.updates[name].batch_no) update.batch_no = p.updates[name].batch_no;
					if (p.updates[name].serial_no) update.serial_no = p.updates[name].serial_no;
					return update;
				})
			);

		let summary = await frappe.xcall(
			"erpnext.stock.doctype.serial_and_batch_bundle.inline_editor.upsert_bundle_entries",
			{
				child_row: Object.assign({}, row, { is_rejected: cint(is_rejected) }),
				doc: frm.doc,
				entries: entries,
				serial_numbers: p.new_entries
					.filter((d) => !d.from_csv && d.serial_number)
					.map((d) => ({ serial_number: d.serial_number, batch_no: d.batch_no })),
				batch_numbers: p.new_entries.filter((d) => !d.from_csv && d.batch_number),
				csv_entries: p.new_entries
					.filter((d) => d.from_csv)
					.map((d) => ({
						serial_no: d.serial_number,
						batch_no: d.batch_number,
						serial_no_id: d.serial_no,
						batch_no_id: d.batch_no,
						qty: d.qty,
					})),
				deleted: p.deleted.map((d) => d.name),
				replace: cint(p.delete_all),
			}
		);

		row[bundle_field] = summary.bundle;
		let qty_field = cint(is_rejected) ? "rejected_qty" : config.qty_field || "qty";
		row[qty_field] = erpnext.stock.get_sbie_row_qty(frm.doc, row, qty_field, summary.total_qty);
		if (row.received_qty != null) {
			row.received_qty = flt(row.qty) + flt(row.rejected_qty);
		}
		delete pending_map[key];
	}
};

erpnext.stock.mount_serial_batch_inline_editor = async function (frm, cdt, cdn) {
	let config = erpnext.stock.get_sbie_config(frm.doc.doctype, cdt);
	if (!config || !frm.fields_dict[config.table]) return;

	let grid_row = frm.fields_dict[config.table].grid?.grid_rows_by_docname?.[cdn];
	let grid_form = grid_row && grid_row.grid_form;
	if (!grid_form) return;

	let editors = [
		{ fieldname: "serial_batch_entries_html", is_rejected: 0 },
		{ fieldname: "rejected_serial_batch_entries_html", is_rejected: 1 },
	];

	let enabled = await erpnext.stock.is_inline_serial_batch_editor_enabled();
	let row = locals[cdt][cdn];
	let show = enabled && row && !row.use_serial_batch_fields && frm.doc.docstatus === 0;

	erpnext.stock.toggle_legacy_bundle_fields(grid_form, show);
	if (show) await frappe.require("serial_batch_inline_editor.bundle.js");

	let editors_store = (frm._sbie_editors = frm._sbie_editors || {});

	for (let editor of editors) {
		let field = grid_form.fields_dict[editor.fieldname];
		if (!field) continue;

		if (!show) {
			field.$wrapper.closest(".form-section").hide();
			continue;
		}

		let key = `${cdn}::${editor.is_rejected}`;
		let existing = editors_store[key];
		if (
			existing &&
			existing.wrapper[0] === field.$wrapper[0] &&
			document.body.contains(field.$wrapper[0]) &&
			existing.wrapper.find(".serial-batch-inline-editor").length
		) {
			continue;
		}

		editors_store[key] = new erpnext.stock.SerialBatchInlineEditor({
			frm,
			cdt,
			cdn,
			wrapper: field.$wrapper,
			is_rejected: editor.is_rejected,
		});
	}
};

erpnext.stock.toggle_legacy_bundle_fields = function (grid_form, editor_active) {
	let legacy_fields = [
		"add_serial_batch_bundle",
		"pick_serial_and_batch",
		"serial_and_batch_bundle",
		"add_serial_batch_for_rejected_qty",
		"rejected_serial_and_batch_bundle",
	];

	for (let fieldname of legacy_fields) {
		let field = grid_form.fields_dict[fieldname];
		if (!field) continue;

		if (editor_active) {
			field.$wrapper.hide();
		} else {
			field.refresh();
		}
	}
};

erpnext.stock.setup_serial_batch_pending_flush = function (doctype) {
	frappe.ui.form.on(doctype, {
		validate(frm) {
			return erpnext.stock.flush_serial_batch_pending(frm);
		},
	});
};

erpnext.stock.setup_inline_serial_batch_editor = function () {
	new Set(erpnext.stock.SBIE_DOCTYPES.map((d) => d.parent)).forEach((doctype) =>
		erpnext.stock.setup_serial_batch_pending_flush(doctype)
	);

	new Set(erpnext.stock.SBIE_DOCTYPES.map((d) => d.child)).forEach((child_doctype) => {
		frappe.ui.form.on(child_doctype, {
			form_render(frm, cdt, cdn) {
				erpnext.stock.mount_serial_batch_inline_editor(frm, cdt, cdn);
			},
			use_serial_batch_fields(frm, cdt, cdn) {
				erpnext.stock.mount_serial_batch_inline_editor(frm, cdt, cdn);
			},
		});
	});
};

erpnext.stock.setup_inline_serial_batch_editor();

erpnext.stock.is_inline_serial_batch_editor_enabled = async function () {
	return cint(frappe.boot.sysdefaults.use_inline_serial_batch_editor);
};

erpnext.stock.get_pick_serial_batch_based_on = async function () {
	return frappe.boot.sysdefaults.pick_serial_and_batch_based_on || "FIFO";
};
