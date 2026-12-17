const CATALOG = "erpnext.manufacturing.page.plant_builder.plant_builder.get_machine_catalog";

export class ProcessOperations {
	constructor(view) {
		this.view = view;
	}

	get frm() {
		return this.view.frm;
	}

	get rows() {
		return (this.frm.doc.operations || [])
			.filter((row) => !cint(row.bom_node_id))
			.sort((a, b) => a.idx - b.idx);
	}

	async add(row) {
		const rows = this.rows;
		row.operation_id = Math.max(0, ...rows.map((other) => cint(other.operation_id))) + 1;
		const previous = rows[rows.indexOf(row) - 1];
		if (row === rows.at(-1) && previous && (await this.is_packing(previous))) {
			[row.idx, previous.idx] = [previous.idx, row.idx];
			this.frm.doc.operations.sort((a, b) => a.idx - b.idx);
		}
		this.update();
	}

	async add_rows(rows) {
		const packing = this.rows.at(-1);
		const before_packing = packing && (await this.is_packing(packing));
		let operation_id = Math.max(0, ...this.rows.map((row) => cint(row.operation_id)));
		for (const values of rows) {
			this.frm.add_child("operations", { ...values, operation_id: ++operation_id });
		}
		if (before_packing) {
			const operations = this.frm.doc.operations;
			operations.push(...operations.splice(operations.indexOf(packing), 1));
			operations.forEach((row, index) => (row.idx = index + 1));
		}
		this.update();
	}

	update() {
		this.set_sequences();
		this.set_finished_good();
		this.remove_orphan_materials();
		this.frm.refresh_field("operations");
		this.view.render();
	}

	set_sequences() {
		let sequence = 0;
		this.rows.forEach((row, index) => {
			if (index === 0) row.is_parallel = 0;
			if (!cint(row.is_parallel)) sequence++;
			row.sequence_id = sequence;
		});
	}

	set_finished_good() {
		const { item_code, skip_semi_finished_goods } = this.frm.doc;
		for (const row of this.rows) {
			if (skip_semi_finished_goods || row.output_item === item_code) row.output_item = null;
		}
		const last = this.rows.at(-1);
		if (last) last.output_item = item_code;
	}

	set_outputs(outputs) {
		const grid_rows = this.frm.fields_dict.operations.grid.grid_rows_by_docname;
		for (const row of this.rows) {
			const output = flt(outputs[cint(row.operation_id)], 3);
			if (flt(row.batch_output_quantity, 3) === output) continue;
			row.batch_output_quantity = output;
			grid_rows[row.name]?.refresh_field("batch_output_quantity");
		}
	}

	remove_orphan_materials() {
		const ids = new Set(this.rows.map((row) => cint(row.operation_id)));
		const keep = (row) => cint(row.bom_node_id) || ids.has(cint(row.operation_id));
		const materials = this.frm.doc.materials || [];
		if (materials.every(keep)) return;

		this.frm.doc.materials = materials.filter(keep);
		this.frm.doc.materials.forEach((row, index) => (row.idx = index + 1));
	}

	async is_packing(row) {
		this.catalog ??= frappe.xcall(CATALOG).catch((error) => {
			this.catalog = null;
			throw error;
		});
		const { workstation_types } = await this.catalog;
		return workstation_types.some((type) => type.name === row.workstation_type && type.is_packing);
	}
}
