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

/** Submitted BOMs that match `txt`, from the search desk's Link field uses. */
export function useBomSearch(txt) {
	return useCall({
		url: "/api/v2/method/frappe.desk.search.search_link",
		method: "GET",
		params: () => ({ doctype: "BOM", txt: txt(), filters: { docstatus: 1 } }),
		immediate: false,
	});
}
