const ISLAND = "erpnext.plant_builder";

export class DesignIsland {
	constructor(view) {
		this.view = view;
	}

	get frm() {
		return this.view.frm;
	}

	get is_process() {
		return this.frm.doc.manufacturing_type === "Process";
	}

	render(container) {
		if (this.target?.isConnected) {
			this.island.update(this.get_props());
			return;
		}

		this.unmount();
		this.target = $(`<div class="design-process"></div>`).appendTo(container.empty()).get(0);
		this.island = frappe.ui.mount_island(ISLAND, this.target, this.get_props());
	}

	unmount() {
		this.island?.unmount();
		this.island = null;
		this.target = null;
	}

	get_props() {
		const design = {
			...this.frm.doc,
			items: this.is_process ? [] : this.get_rows("items"),
			operations: this.get_rows("operations"),
			materials: this.is_process ? this.get_rows("materials") : [],
			secondary_items: this.get_rows("secondary_items"),
		};
		return {
			design: JSON.parse(JSON.stringify(design)),
			host: this.is_process ? null : this.get_host(),
			readOnly: !this.view.is_editable(),
			onChange: (rows) => this.set_rows(rows),
			onUpdate: (values) => this.frm.set_value(values),
			onOutputs: (outputs) => this.view.operations.set_outputs(outputs),
		};
	}

	get_host() {
		const view = this.view;
		return {
			images: { ...view.item_images },
			selected: [...(view.selected_node_ids || [])],
			hasModel: Boolean(view.viewer),
			hasGeometry: (node_id) => view.has_geometry(node_id),
			newItemValues: (node_id) => view.get_new_item_values(node_id),
			select: (node_ids) => view.highlight_nodes(node_ids),
			run: (action, node_id) => view.actions.run(action, node_id),
			getRoutingOperations: () => view.actions.get_routing_operations(),
		};
	}

	get_tables() {
		return this.is_process ? ["materials"] : ["items", "operations", "secondary_items"];
	}

	get_rows(table) {
		if (!this.is_process) return this.frm.doc[table] || [];

		return (this.frm.doc[table] || []).filter(
			(row) => !cint(row.bom_node_id) && !(table === "materials" && row.from_operation_id)
		);
	}

	set_rows(rows) {
		for (const table of this.get_tables()) {
			const managed = this.get_rows(table);
			const by_name = Object.fromEntries(managed.map((row) => [row.name, row]));
			const others = (this.frm.doc[table] || []).filter((row) => !managed.includes(row));
			const ordered = rows[table].map((values) => {
				const row = by_name[values.name] || this.frm.add_child(table);
				return Object.assign(row, { ...values, name: row.name });
			});
			this.frm.doc[table] = [...others, ...ordered];
			this.frm.doc[table].forEach((row, index) => (row.idx = index + 1));
		}
		this.frm.dirty();
		this.view.index_parts();
		this.view.placement_panel.sync();
		this.view.render_summary();
	}
}
