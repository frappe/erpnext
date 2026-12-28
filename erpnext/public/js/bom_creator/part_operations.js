export class PartOperations {
	constructor(view) {
		this.view = view;
	}

	get frm() {
		return this.view.frm;
	}

	add(row) {
		this.set_level(row, this.view.open_node_id || 0);
		this.update();
	}

	add_rows(rows, node_id = this.view.open_node_id || 0) {
		for (const values of rows) this.set_level(this.frm.add_child("operations", values), node_id);
		this.update();
	}

	add_secondary_item(row, node_id = this.view.open_node_id || 0) {
		row.bom_node_id = node_id;
		row.assembly = this.view.get_node_label(node_id);
		this.frm.refresh_field("secondary_items");
	}

	set_level(row, node_id) {
		const rows = this.frm.doc.operations;
		row.bom_node_id = node_id;
		row.operation_id = Math.max(0, ...rows.map((other) => cint(other.operation_id))) + 1;
	}

	update() {
		this.sync();
		this.frm.refresh_field("operations");
		this.frm.refresh_field("secondary_items");
		this.view.render();
	}

	sync() {
		const state = this.get_state();
		this.remove_orphans();
		this.group_by_assembly();
		this.set_assemblies();
		this.set_assembly_outputs();
		this.set_sequences();
		this.set_part_operations();
		return this.get_state() !== state;
	}

	get_state() {
		const doc = this.frm.doc;
		return JSON.stringify([
			doc.operations,
			doc.secondary_items,
			(doc.items || []).map((row) => row.operation_id),
		]);
	}

	remove_orphans() {
		const node_ids = new Set((this.frm.doc.items || []).map((row) => cint(row.node_id)));
		for (const table of ["operations", "secondary_items"]) {
			const rows = this.frm.doc[table] || [];
			const kept = rows.filter((row) => !cint(row.bom_node_id) || node_ids.has(cint(row.bom_node_id)));
			if (kept.length === rows.length) continue;

			this.frm.doc[table] = kept;
			kept.forEach((row, index) => (row.idx = index + 1));
		}
	}

	group_by_assembly() {
		const rows = (this.frm.doc.operations || []).sort((a, b) => a.idx - b.idx);
		const levels = [...new Set(rows.map((row) => cint(row.bom_node_id)))];
		const level = (row) => levels.indexOf(cint(row.bom_node_id));
		rows.sort((a, b) => level(a) - level(b) || a.idx - b.idx);
		rows.forEach((row, index) => (row.idx = index + 1));
	}

	set_assemblies() {
		for (const row of [...(this.frm.doc.operations || []), ...(this.frm.doc.secondary_items || [])]) {
			row.assembly = this.view.get_node_label(cint(row.bom_node_id));
		}
	}

	set_assembly_outputs() {
		const last_rows = {};
		for (const row of this.frm.doc.operations || []) last_rows[cint(row.bom_node_id)] = row;

		const skip = cint(this.frm.doc.skip_semi_finished_goods);
		for (const row of this.frm.doc.operations || []) {
			if (skip || row.output_item === this.get_item_code(cint(row.bom_node_id))) row.output_item = null;
		}
		for (const [node_id, row] of Object.entries(last_rows)) {
			row.output_item = this.get_item_code(cint(node_id)) || null;
		}
	}

	set_sequences() {
		const sequence_ids = {};
		for (const row of this.frm.doc.operations || []) {
			const node_id = cint(row.bom_node_id);
			if (!(node_id in sequence_ids)) row.is_parallel = 0;
			if (!cint(row.is_parallel)) sequence_ids[node_id] = (sequence_ids[node_id] || 0) + 1;
			row.sequence_id = sequence_ids[node_id];
		}
	}

	get_item_code(node_id) {
		return node_id ? this.view.get_part(node_id)?.item_code : this.frm.doc.item_code;
	}

	set_part_operations() {
		const ids = {};
		for (const row of this.frm.doc.operations || []) {
			(ids[cint(row.bom_node_id)] ??= []).push(cint(row.operation_id));
		}
		for (const part of this.frm.doc.items || []) {
			const level_ids = ids[cint(part.parent_node_id)] || [];
			if (!level_ids.includes(cint(part.operation_id))) part.operation_id = level_ids[0] || 0;
		}
	}
}
