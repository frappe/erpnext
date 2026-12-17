import { DesignIsland } from "./design_island";
import { ModelViewer } from "./model_viewer";
import { PartActions } from "./part_actions";
import { PlacementPanel } from "./placement_panel";
import { ProcessOperations } from "./process_operations";

export class DesignView {
	constructor(frm) {
		this.frm = frm;
		this.wrapper = $(frm.fields_dict.design_view.wrapper);
		this.item_images = {};
		this.placement_panel = new PlacementPanel(this);
		this.island = new DesignIsland(this);
		this.actions = new PartActions(this);
		this.operations = new ProcessOperations(this);
	}

	get is_process() {
		return this.frm.doc.manufacturing_type === "Process";
	}

	refresh() {
		const doc = this.frm.doc;
		const has_model =
			!this.is_process && !doc.with_operations && /\.(step|stp)$/i.test(doc.design_file || "");
		const layout_key = `${doc.name}:${doc.design_file}:${doc.manufacturing_type}:${doc.with_operations}`;

		if (this.layout_key !== layout_key) {
			this.layout_key = layout_key;
			this.make_layout(has_model);
		}

		this.render();
	}

	make_layout(has_model) {
		this.island.unmount();
		this.viewer?.destroy();
		this.viewer = null;
		this.geometry = {};
		this.wrapper.html(`
			<style>
				.bom-creator-view { display: flex; gap: var(--margin-lg); height: 680px; margin-bottom: var(--margin-md); }
				.bom-creator-view .design-panel { flex: 1; min-width: 0; display: flex; flex-direction: column; }
				.bom-creator-view .design-body { flex: 1; min-height: 0; overflow: hidden;
					border: 1px solid var(--border-color); border-radius: var(--radius-md); }
				.bom-creator-view .design-process { height: 100%; }
				.bom-creator-view .design-process .link-btn {
					top: 1px; right: 1px; height: calc(100% - 2px); padding: 0 6px;
					background-color: var(--fg-color); border-radius: 0 7px 7px 0;
				}
				.bom-creator-view .design-model {
					flex: 0 0 34%; position: relative; border: 1px solid var(--border-color);
					border-radius: var(--radius-md); overflow: hidden; background: var(--subtle-fg);
				}
				.bom-creator-view.is-process { height: auto; }
				.bom-creator-view.is-process .design-body { overflow: visible; border: 0; border-radius: 0; }
				@media (max-width: 991px) {
					.bom-creator-view { flex-direction: column; height: auto; }
					.bom-creator-view .design-model { flex: none; height: 360px; }
					.bom-creator-view .design-body { height: 680px; flex: none; }
				}
			</style>
			<div class="bom-creator-view ${this.is_process ? "is-process" : ""}">
				<div class="design-model" style="${has_model ? "" : "display:none;"}">
					<div class="design-model-message text-muted" style="position:absolute;inset:0;display:flex;
						align-items:center;justify-content:center;pointer-events:none;">${__("Loading 3D model...")}</div>
				</div>
				<div class="design-panel">
					<div class="design-body"></div>
					<div class="design-summary text-muted small" style="display:flex;flex-wrap:wrap;gap:4px 16px;
						padding-top:var(--margin-sm);"></div>
				</div>
			</div>`);

		if (has_model) this.load_model();
	}

	async load_model() {
		const message = this.wrapper.find(".design-model-message");
		this.viewer = new ModelViewer(this.wrapper.find(".design-model").get(0), (path) =>
			this.highlight_nodes(this.get_node_ids_for_path(path))
		);

		try {
			this.placement_panel.attach(this.viewer);
			await this.viewer.load(this.frm.doc.design_file);
			message.remove();
			this.geometry = {};
			this.render();
		} catch (error) {
			message.text(error.message);
		}
	}

	render() {
		this.index_parts();
		this.load_item_images();
		this.placement_panel.sync();
		this.island.render(this.wrapper.find(".design-body"));
		this.render_summary();
	}

	render_summary() {
		const texts = this.is_process ? this.get_operation_summary() : this.get_tree_summary();
		this.wrapper.find(".design-summary").html(texts.map((text) => `<span>${text}</span>`).join(""));
	}

	get_operation_summary() {
		const operations = this.frm.doc.operations || [];
		const minutes = operations.reduce((total, row) => total + flt(row.time_in_mins), 0);
		return [
			operations.length === 1 ? __("1 operation") : __("{0} operations", [operations.length]),
			__("{0} minutes", [format_number(minutes, null, 0)]),
			this.get_cost_summary(),
		].filter(Boolean);
	}

	get_tree_summary() {
		const all_parts = this.frm.doc.items || [];
		const parts = all_parts.filter((part) => !this.is_excluded(part));
		const has_children = new Set(parts.map((part) => part.parent_node_id));
		const assemblies = new Set(
			parts
				.filter((part) => has_children.has(part.node_id))
				.map((part) => part.item_code || part.node_id)
		);
		const unmapped = this.frm.doc.docstatus === 1 ? parts.filter((part) => !part.item_code).length : 0;
		const removed = all_parts.filter((part) => part.exclude_from_bom).length;
		const operation_rows = this.frm.doc.with_operations ? this.frm.doc.operations || [] : [];
		const operations = operation_rows.length;
		const stage_boms = operation_rows.filter((row) => row.is_subcontracted).length;
		const boms = assemblies.size + 1 + stage_boms;
		return [
			parts.length === 1 ? __("1 part") : __("{0} parts", [parts.length]),
			operations === 1 ? __("1 operation") : operations ? __("{0} operations", [operations]) : "",
			removed ? __("{0} removed from BOM", [removed]) : "",
			unmapped ? __("{0} parts not mapped", [unmapped]) : "",
			boms === 1 ? __("1 BOM will be created") : __("{0} BOMs will be created", [boms]),
			this.get_cost_summary(),
		].filter(Boolean);
	}

	get_cost_summary() {
		const cost = flt(this.frm.doc.raw_material_cost);
		return cost ? __("Total Cost {0}", [format_currency(cost, this.frm.doc.currency)]) : "";
	}

	is_excluded(part) {
		for (let current = part; current; current = this.get_part(current.parent_node_id)) {
			if (current.exclude_from_bom) return true;
		}
		return false;
	}

	index_parts() {
		this.parts_by_node = {};
		this.children = {};
		for (const row of this.frm.doc.items || []) {
			this.parts_by_node[row.node_id] = row;
			(this.children[row.parent_node_id || 0] ??= []).push(row);
		}
	}

	is_editable() {
		return this.frm.events.is_design_editable(this.frm);
	}

	get_part(node_id) {
		return this.parts_by_node[node_id];
	}

	get_node_label(node_id) {
		if (!node_id) return this.frm.doc.design_name || __("Finished Good");
		const part = this.get_part(node_id);
		return part ? part.part_name || part.part_number : __("Missing Part");
	}

	highlight_nodes(node_ids) {
		this.selected_node_ids = new Set(node_ids);
		this.island.render(this.wrapper.find(".design-body"));
		const matchers = [...this.selected_node_ids]
			.map((node_id) => this.get_part(node_id))
			.filter(Boolean)
			.map((part) => this.get_matcher(part));
		this.viewer?.highlight((path) => matchers.some((matches) => matches(path)));
	}

	get_matcher(part) {
		const [top = part, ...ancestors] = this.get_ancestors(part);
		const names = this.get_names(part);
		const has_name = (row, name) => [row.part_name, row.part_number].includes(name);
		return (path) => {
			let index = this.get_top_index(path);
			if (!has_name(top, path[index])) return false;

			for (const ancestor of ancestors) {
				const found = path.findIndex(
					(name, position) => position > index && has_name(ancestor, name)
				);
				if (found > index) index = found;
			}
			return path.slice(top === part ? index : index + 1).some((name) => names.has(name));
		};
	}

	get_ancestors(part) {
		const ancestors = [];
		for (
			let parent = this.get_part(part.parent_node_id);
			parent;
			parent = this.get_part(parent.parent_node_id)
		) {
			ancestors.unshift(parent);
		}
		return ancestors;
	}

	get_names(part) {
		const names = new Set([part.part_name, part.part_number]);
		(this.children[part.node_id] || []).forEach((child) =>
			this.get_names(child).forEach((name) => names.add(name))
		);
		return names;
	}

	get_top_index(path) {
		const root = path.findIndex((name) =>
			[this.frm.doc.design_name, this.frm.doc.part_number].includes(name)
		);
		return root >= 0 ? root + 1 : path.findIndex(Boolean);
	}

	get_node_ids_for_path(path) {
		if (!path) return [];
		const parts = (this.frm.doc.items || []).filter(
			(part) => !part.is_expandable && this.get_matcher(part)(path)
		);
		return parts.slice(0, 1).map((part) => part.node_id);
	}

	load_item_images(item_codes) {
		const doc = this.frm.doc;
		const codes = (item_codes || [doc.item_code, ...(doc.items || []).map((part) => part.item_code)])
			.filter(Boolean)
			.filter((code) => item_codes || !(code in this.item_images));
		if (!codes.length) return Promise.resolve();

		codes.forEach((code) => (this.item_images[code] ??= ""));
		return frappe.db
			.get_list("Item", {
				filters: { name: ["in", codes] },
				fields: ["name", "image"],
				limit: codes.length,
			})
			.then((items) => {
				items.forEach((item) => (this.item_images[item.name] = item.image || ""));
				this.render();
			});
	}

	get_new_item_values(node_id) {
		const doc = this.frm.doc;
		const part = this.get_part(node_id);
		const item_code = part ? part.part_number : doc.part_number || doc.design_name;
		const item_name = part ? part.part_name || part.part_number : doc.design_name;
		return {
			item_code,
			item_name,
			description: part?.description || item_name,
			...(doc.item_group ? { item_group: doc.item_group } : {}),
		};
	}

	has_geometry(node_id) {
		if (!this.viewer?.meshes.length) return false;
		if (!node_id) return true;
		if (this.get_part(node_id)?.model_file) return true;

		this.geometry ??= {};
		if (!(node_id in this.geometry)) {
			const matches = this.get_matcher(this.get_part(node_id));
			this.geometry[node_id] = this.viewer.meshes.some((mesh) => matches(mesh.userData.path));
		}
		return this.geometry[node_id];
	}

	async capture_node_image(node_id) {
		const part = this.get_part(node_id);
		if (part?.model_file) {
			return this.viewer.capture_meshes(
				await this.viewer.placement.get_template_meshes(part.model_file)
			);
		}

		const matches = part ? this.get_matcher(part) : () => true;
		return this.viewer.capture(matches, { single: Boolean(part && !part.is_expandable) });
	}

	async save_item_image(item_code, data_url) {
		const form = new FormData();
		form.append("file", await (await fetch(data_url)).blob(), `${item_code}.png`);
		Object.entries({ is_private: "0", doctype: "Item", docname: item_code, fieldname: "image" }).forEach(
			([key, value]) => form.append(key, value)
		);
		const response = await fetch("/api/method/upload_file", {
			method: "POST",
			body: form,
			headers: { "X-Frappe-CSRF-Token": frappe.csrf_token },
		});
		if (!response.ok) frappe.throw(__("The item image could not be uploaded."));

		await this.set_item_image(item_code, (await response.json()).message.file_url);
	}

	async set_item_image(item_code, file_url) {
		await frappe.db.set_value("Item", item_code, "image", file_url);
		this.item_images[item_code] = file_url;
		this.render();
	}

	async make_item_images(item_codes) {
		await this.load_item_images(item_codes);
		const doc = this.frm.doc;
		for (const item_code of item_codes) {
			const node_id =
				item_code === doc.item_code
					? 0
					: (doc.items || []).find((part) => part.item_code === item_code)?.node_id;
			if (node_id === undefined || this.item_images[item_code] || !this.has_geometry(node_id)) continue;
			await this.save_item_image(item_code, await this.capture_node_image(node_id));
		}
	}

	destroy() {
		this.viewer?.destroy();
	}
}
