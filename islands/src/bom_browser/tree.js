/**
 * The BOM tree as the browser draws it: the API's rows, scaled to the quantity to produce.
 *
 * The API gives each row its qty per the parent BOM's quantity. A row needs
 * `parent qty / parent BOM qty` times that. A sub-assembly's own rows scale from the stock qty
 * the row needs, because a BOM's quantity is in its item's stock UOM.
 */
export function buildTree(rows, qty) {
	return scale(rows, qty, "", 1, []);
}

function scale(rows, parent_qty, prefix, level, path) {
	return rows.map((row, index) => {
		const name = prefix ? `${prefix}.${index + 1}` : String(index + 1);
		const factor = row.parent_bom_qty ? parent_qty / row.parent_bom_qty : 0;
		const required_stock_qty = row.stock_qty * factor;
		const node = {
			...row,
			name,
			level,
			path,
			kind: kindOf(row),
			required_qty: row.qty * factor,
			required_stock_qty,
			amount: row.base_amount * factor,
			children: [],
		};
		node.children = scale(row.children, required_stock_qty, name, level + 1, [
			...path,
			row.item_name || row.item_code,
		]);
		return node;
	});
}

function kindOf(row) {
	if (!row.bom_no) return "raw";
	return row.is_phantom_item ? "phantom" : "sub";
}

export function flatten(nodes) {
	const out = [];
	const walk = (list) =>
		list.forEach((node) => {
			out.push(node);
			walk(node.children);
		});
	walk(nodes);
	return out;
}

/** What the run is short of, in the stock UOM. */
export const shortage = (node) => Math.max((node.required_stock_qty || 0) - (node.actual_qty || 0), 0);

/**
 * The materials the run consumes, summed by item in the stock UOM. Phantoms and sub-assemblies
 * explode into their rows. A row marked "Do Not Explode" is consumed as it is.
 */
export function explode(nodes) {
	const totals = new Map();
	const walk = (list) => {
		for (const node of list) {
			if (node.children.length && !node.do_not_explode) {
				walk(node.children);
				continue;
			}
			const total = totals.get(node.item_code) || {
				name: node.item_code,
				item_code: node.item_code,
				item_name: node.item_name,
				stock_uom: node.stock_uom,
				actual_qty: node.actual_qty,
				required_stock_qty: 0,
				amount: 0,
				used_in: [],
			};
			total.required_stock_qty += node.required_stock_qty;
			total.amount += node.amount;
			const parent = node.path[node.path.length - 1];
			if (parent && !total.used_in.includes(parent)) total.used_in.push(parent);
			totals.set(node.item_code, total);
		}
	};
	walk(nodes);
	return [...totals.values()];
}

/**
 * The operations of every BOM in the run, deepest level first: the order the shop floor builds
 * in. Time and cost scale from each BOM's quantity.
 */
export function operationsFor(data, qty, nodes) {
	const out = [];
	const add = (bom, make_qty, level) => {
		const header = data.boms[bom];
		const factor = header?.quantity ? make_qty / header.quantity : 0;
		(data.operations[bom] || []).forEach((operation) => {
			out.push({
				...operation,
				name: `${out.length}`,
				bom,
				item_name: header.item_name,
				level,
				time_in_mins: operation.time_in_mins * factor,
				cost: operation.base_operating_cost * factor,
			});
		});
	};

	nodes
		.filter((node) => node.kind === "sub")
		.sort((a, b) => b.level - a.level)
		.forEach((node) => add(node.bom_no, node.required_stock_qty, node.level));
	add(data.bom.name, qty, 0);
	return out;
}
