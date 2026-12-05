import { mountVueIsland } from "@framework/ui/island";

import BomBrowser from "./BomBrowser.vue";

export const mount = (el, context) => mountVueIsland(el, { ...context, component: BomBrowser });
