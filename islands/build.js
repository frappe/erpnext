import { buildIslands } from "@framework/ui/vite/island";

await buildIslands({
	app: "erpnext",
	root: import.meta.dirname,
	entries: {
		"erpnext.bom_browser": "src/bom_browser/index.js",
		"erpnext.plant_builder": "src/plant_builder/index.js",
		"erpnext.project_costing": "src/project_costing/index.js",
		"erpnext.project_overview": "src/project_overview/index.js",
		"erpnext.project_tasks": "src/project_tasks/index.js",
	},
	production: process.argv.includes("--production"),
	watch: process.argv.includes("--watch"),
});
