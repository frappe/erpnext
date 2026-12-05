import { useCall } from "frappe-ui";

const METHOD = "/api/v2/method/erpnext.manufacturing.page.bom_browser.bom_browser";

// GET, as desk keeps its CSRF token where frappe-ui does not read it, and a read needs none.

/** Every level of a BOM. */
export function useBomTree(bom) {
	return useCall({
		url: `${METHOD}.get_bom_tree`,
		method: "GET",
		params: () => ({ bom: bom() }),
		refetch: true,
	});
}

/** Submitted BOMs, filtered by `txt`. */
export function useBoms(txt) {
	return useCall({
		url: `${METHOD}.get_boms`,
		method: "GET",
		params: () => ({ txt: txt() }),
		refetch: true,
	});
}
