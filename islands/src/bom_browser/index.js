import { setConfig } from "frappe-ui";
import { mountVueIsland } from "@framework/ui/island";

import BomBrowser from "./BomBrowser.vue";

// frappe-ui reads the CSRF token from `window.csrf_token`, which desk does not set. The BOM
// filter is framework's Link field, and it posts its search, so it needs desk's token.
const configure = () =>
	setConfig("requestHeaders", () => {
		const token = window.frappe?.csrf_token;
		return token ? { "X-Frappe-CSRF-Token": token } : {};
	});

export const mount = (el, context) => mountVueIsland(el, { ...context, component: BomBrowser, configure });
