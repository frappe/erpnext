export class PartActions {
	constructor(view) {
		this.view = view;
	}

	get frm() {
		return this.view.frm;
	}

	run(action, node_id) {
		const part = this.view.get_part(node_id);
		const actions = {
			image: () => this.set_image(node_id),
			upload_model: () => this.upload_model(part),
			place: () => this.view.placement_panel.start(node_id),
			get_items_from_bom: () => this.get_items_from_bom(node_id, part.item_code),
			include_existing_bom: () => this.include_existing_bom(part),
			process_loss: () => this.set_process_loss(part),
		};
		actions[action]?.();
	}

	update(part, values) {
		Object.assign(part, values);
		this.frm.dirty();
		this.view.render();
	}

	set_process_loss(part) {
		frappe.prompt(
			{
				fieldname: "process_loss_percentage",
				fieldtype: "Percent",
				label: __("Process Loss %"),
				non_negative: 1,
				default: part.process_loss_percentage,
				description: __(
					"Share of the quantity of {0} that is lost in production. It is set on its BOM.",
					[frappe.utils.escape_html(part.part_name || part.part_number)]
				),
			},
			({ process_loss_percentage }) => this.update(part, { process_loss_percentage }),
			__("Set Process Loss"),
			__("Set")
		);
	}

	upload_model(part) {
		new frappe.ui.FileUploader({
			doctype: this.frm.is_new() ? null : this.frm.doctype,
			docname: this.frm.is_new() ? null : this.frm.docname,
			restrictions: { allowed_file_types: [".step", ".stp", ".stl", ".glb"] },
			on_success: (file) => this.update(part, { model_file: file.file_url }),
		});
	}

	async set_image(node_id) {
		const item_code = node_id ? this.view.get_part(node_id).item_code : this.frm.doc.item_code;
		if (this.view.has_geometry(node_id)) {
			await this.view.save_item_image(item_code, await this.view.capture_node_image(node_id));
			frappe.show_alert({ message: __("Item image updated"), indicator: "green" });
			return;
		}

		new frappe.ui.FileUploader({
			doctype: "Item",
			docname: item_code,
			fieldname: "image",
			restrictions: { allowed_file_types: ["image/*"] },
			on_success: (file) => this.view.set_item_image(item_code, file.file_url),
		});
	}

	async get_items_from_bom(node_id, item_code) {
		const default_bom = (await frappe.db.get_value("Item", item_code, "default_bom")).message
			?.default_bom;
		const dialog = new frappe.ui.Dialog({
			title: __("Get Items from BOM"),
			fields: [
				{
					fieldname: "bom_no",
					fieldtype: "Link",
					options: "BOM",
					label: __("BOM"),
					reqd: 1,
					default: default_bom,
					get_query: () => ({ filters: { item: item_code, docstatus: 1 } }),
				},
				{
					fieldname: "include_sub_assemblies",
					fieldtype: "Check",
					label: __("Include Items of Sub-Assemblies"),
					description: __("Add the items of each sub-assembly BOM under the sub-assembly."),
				},
			],
			primary_action_label: __("Get Items"),
			primary_action: async (values) => {
				const { message: rows } = await frappe.call({
					method: "erpnext.manufacturing.doctype.bom_creator.bom_creator.get_bom_tree",
					type: "QUERY",
					args: values,
				});
				dialog.hide();
				const count = this.add_bom_rows(node_id, rows);
				this.frm.dirty();
				this.view.render();
				frappe.show_alert({ message: __("{0} items added", [count]), indicator: "green" });
			},
		});
		dialog.show();
	}

	async include_existing_bom(part) {
		const default_bom =
			part.bom_no ||
			(await frappe.db.get_value("Item", part.item_code, "default_bom")).message?.default_bom;
		const parts = (this.view.children[part.node_id] || []).filter((child) => !child.exclude_from_bom);
		const dialog = new frappe.ui.Dialog({
			title: __("Include Existing BOM"),
			fields: [
				{
					fieldname: "bom_no",
					fieldtype: "Link",
					options: "BOM",
					label: __("BOM"),
					reqd: 1,
					default: default_bom,
					get_query: () => ({ filters: { item: part.item_code, docstatus: 1, is_active: 1 } }),
					description: parts.length
						? __("The parts under {0} will be removed from the BOM.", [
								frappe.utils.escape_html(part.part_name || part.part_number),
						  ])
						: "",
				},
			],
			primary_action_label: __("Include"),
			primary_action: ({ bom_no }) => {
				dialog.hide();
				for (const child of parts) {
					if (child.source === "Manual") this.remove_part(child);
					else child.exclude_from_bom = 1;
				}
				this.update(part, { bom_no, do_not_explode: 0 });
			},
		});
		dialog.show();
	}

	get_routing_rows(description) {
		return new Promise((resolve) => {
			const dialog = new frappe.ui.Dialog({
				title: __("Add Routing"),
				fields: [
					{
						fieldname: "routing",
						fieldtype: "Link",
						options: "Routing",
						label: __("Routing"),
						reqd: 1,
						get_query: () => ({ filters: { disabled: 0 } }),
						description,
					},
				],
				primary_action_label: __("Add Operations"),
				primary_action: async ({ routing }) => {
					const { operations } = await frappe.db.get_doc("Routing", routing);
					if (!operations?.length) {
						frappe.throw(
							__("Routing {0} has no operations.", [frappe.utils.escape_html(routing)])
						);
					}
					dialog.hide();
					resolve(this.get_operation_rows(operations));
				},
			});
			dialog.show();
		});
	}

	get_operation_rows(routing_operations) {
		const ordered = [...routing_operations].sort(
			(a, b) => cint(a.sequence_id) - cint(b.sequence_id) || a.idx - b.idx
		);
		return ordered.map((row, index) => ({
			operation: row.operation,
			workstation_type: row.workstation_type,
			workstation: row.workstation,
			time_in_mins: flt(row.time_in_mins),
			is_subcontracted: this.view.is_process ? 0 : cint(row.is_subcontracted),
			is_parallel: index && cint(row.sequence_id) === cint(ordered[index - 1].sequence_id) ? 1 : 0,
		}));
	}

	async add_routing(node_id = this.view.open_node_id) {
		const assembly = frappe.utils.escape_html(this.view.get_node_label(node_id));
		const rows = await this.get_routing_rows(
			this.view.is_process
				? __("Its operations are added to the Operations table.")
				: __("Its operations are added after the operations of {0}.", [`<b>${assembly}</b>`])
		);
		await this.view.operations.add_rows(rows, node_id);
	}

	add_bom_rows(parent_node_id, rows) {
		let count = 0;
		for (const { children, ...values } of rows) {
			const node_id = Math.max(0, ...(this.frm.doc.items || []).map((row) => cint(row.node_id))) + 1;
			const row = frappe.model.add_child(this.frm.doc, "BOM Creator Item", "items");
			Object.assign(row, values, {
				node_id,
				parent_node_id,
				part_number: values.item_code,
				part_name: values.item_name || values.item_code,
				source: "Manual",
			});
			count += 1 + this.add_bom_rows(node_id, children);
		}
		return count;
	}

	remove_part(part) {
		(this.view.children[part.node_id] || []).forEach((child) => this.remove_part(child));
		frappe.model.clear_doc(part.doctype, part.name);
	}
}
