frappe.provide("erpnext.stock");

// map the serial / batch tracked raw materials of a stock entry or subcontracting receipt to the finished goods
erpnext.stock.map_raw_materials_to_finished_goods = async (frm) => {
	const is_submitted = frm.doc.docstatus === 1;
	if (!is_submitted && frm.is_dirty()) {
		await frm.save();
	}

	const method = "erpnext.stock.doctype.stock_entry.services.serial_batch";
	const voucher = { voucher_type: frm.doctype, voucher_no: frm.doc.name };
	const mapping = await frappe.xcall(`${method}.get_voucher_fg_mapping`, voucher, "GET");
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
	// a batch received in several rows of a subcontracting receipt is one choice
	const goods = [...new Map(fg_rows.map((row) => [`${row.fg_field}:${row.value}`, row])).values()];
	goods.forEach((row) => {
		const shared = goods.some((other) => other !== row && other.label === row.label);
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
	const get_mapped_label = (row) =>
		get_label("fg_serial_no", row.fg_serial_no) || get_label("fg_batch_no", row.fg_batch_no);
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
				options: `<p class="text-muted">${
					frm.doc.purpose === "Disassemble"
						? __(
								"Pick the finished good serial / batch each part came out of. The Serial No and Batch Traceability report uses this mapping."
						  )
						: __(
								"Pick the finished good serial / batch each raw material went into. The Serial No and Batch Traceability report uses this mapping."
						  )
				}</p>`,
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
					fg_value: get_mapped_label(row),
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
					// a subcontracting receipt's raw material only goes into the finished good of its own row
					...(raw_materials.some((row) => row.fg_item_code)
						? [
								{
									// not a Link: that would show it with the raw material's item name
									fieldtype: "Data",
									fieldname: "fg_item_code",
									label: __("For Finished Good"),
									in_list_view: 1,
									read_only: 1,
								},
						  ]
						: []),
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
			{
				fieldtype: "Button",
				fieldname: "split_batch",
				label: __("Split Selected Batch"),
				description: __("Share a batch between finished goods, before the entry is submitted"),
				hidden: is_submitted,
				click: () => split_selected_batch(),
			},
		],
		primary_action_label: __("Save"),
		primary_action: async (values) => {
			const rows_by_entry = {};
			(values.raw_materials || []).forEach((row) => {
				(rows_by_entry[row.entry] ||= []).push(row);
			});

			// a split batch sends each part with its quantity; the quantity of the others shows a batch split
			// by someone else meanwhile
			const mapping = {};
			Object.entries(rows_by_entry).forEach(([entry, rows]) => {
				mapping[entry] =
					rows.length === 1
						? { ...targets[rows[0].fg_value], qty: rows[0].qty }
						: rows.map((row) => ({ target: targets[row.fg_value] || null, qty: row.qty }));
			});

			await frappe.xcall(`${method}.set_voucher_fg_mapping`, { ...voucher, mapping });

			dialog.hide();
			frappe.show_alert({ message: __("Mapping saved"), indicator: "green" });
			if (Object.values(rows_by_entry).some((rows) => rows.length > 1)) {
				frm.reload_doc();
			}
		},
		secondary_action_label: __("Auto Assign"),
		secondary_action: () => {
			const grid = dialog.fields_dict.raw_materials.grid;
			// a subcontracting receipt's supplied item only goes into the finished goods of its own row
			const get_group_goods = (group) =>
				fg_rows
					.filter((row) => (row.group || null) === (group || null))
					.map(({ fg_field, value, qty, pending_qty }) => ({
						label: get_label(fg_field, value),
						qty,
						pending_qty: pending_qty || 0,
					}));

			// raw materials mapped before submit are not in the dialog, but count towards the shares
			const mapped_rows = mapping.raw_materials
				.filter((row) => !raw_materials.includes(row))
				.map((row) => ({ ...row, fg_value: get_mapped_label(row) }));

			const rows_by_item = {};
			const all_rows = [...mapped_rows, ...grid.df.data];
			const is_other_part_mapped = (row, label) =>
				!row.serial_no &&
				all_rows.some(
					(other) =>
						other !== row &&
						other.parent === row.parent &&
						other.batch_no === row.batch_no &&
						other.fg_value === label
				);
			all_rows.forEach((row) => {
				const group_goods = get_group_goods(row.group);
				// a single finished good serial / batch takes every raw material, but one part of a split batch
				if (group_goods.length === 1 && !group_goods[0].pending_qty) {
					const { label } = group_goods[0];
					if (!is_other_part_mapped(row, label)) row.fg_value = label;
				} else if (row.serial_no) {
					(rows_by_item[`${row.group || ""}:${row.item_code}`] ||= []).push(row);
				}
			});

			// share the serial nos not mapped yet by the qty of each finished good, in order, like
			// get_fg_shares does on submit; the share of a pending qty stays unmapped until then
			Object.values(rows_by_item).forEach((rows) => {
				const group_goods = get_group_goods(rows[0].group);
				if (!group_goods.length) return;

				const total_qty = group_goods.reduce(
					(total, good) => total + good.qty,
					group_goods[0].pending_qty
				);
				const counts = {};
				rows.forEach((row) => (counts[row.fg_value] = (counts[row.fg_value] || 0) + 1));

				rows.filter((row) => !row.fg_value).forEach((row) => {
					const good = group_goods.find(
						({ label, qty }) =>
							(counts[label] || 0) < Math.ceil(flt((rows.length * qty) / total_qty, 9))
					);
					if (!good) return;

					row.fg_value = good.label;
					counts[good.label] = (counts[good.label] || 0) + 1;
				});
			});

			grid.refresh();
		},
	});

	const split_selected_batch = () => {
		const grid = dialog.fields_dict.raw_materials.grid;
		const selected = grid.get_selected_children();
		if (selected.length !== 1 || !selected[0].batch_no || selected[0].serial_no) {
			frappe.msgprint(__("Select one batch to split"));
			return;
		}

		const row = selected[0];
		frappe.prompt(
			{ fieldtype: "Float", fieldname: "qty", label: __("Qty to Split Off"), reqd: 1 },
			({ qty }) => {
				if (qty <= 0 || qty >= row.qty) {
					frappe.msgprint(__("Enter a quantity more than 0 and less than {0}", [row.qty]));
					return;
				}

				// without the float error of the subtraction
				row.qty = flt(row.qty - qty, 9);
				const { entry, parent, item_code, item_name, fg_item_code, batch_no, group } = row;
				const data = grid.df.data;
				data.splice(data.indexOf(row) + 1, 0, {
					entry,
					parent,
					item_code,
					item_name,
					fg_item_code,
					batch_no,
					group,
					qty,
				});
				grid.refresh();
			},
			__("Split Batch")
		);
	};

	dialog.show();
};
