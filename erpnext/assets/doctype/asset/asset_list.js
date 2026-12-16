frappe.listview_settings["Asset"] = {
	add_fields: ["status", "docstatus"],
	has_indicator_for_draft: 1,
	get_indicator: function (doc) {
		if (doc.status === "Fully Depreciated") {
			return [__("Fully Depreciated", null, "Asset"), "green", "status,=,Fully Depreciated"];
		} else if (doc.status === "Partially Depreciated") {
			return [__("Partially Depreciated", null, "Asset"), "grey", "status,=,Partially Depreciated"];
		} else if (doc.status === "Sold") {
			return [__("Sold", null, "Asset"), "green", "status,=,Sold"];
		} else if (doc.status === "Work In Progress") {
			return [__("Work In Progress", null, "Asset"), "orange", "status,=,Work In Progress"];
		} else if (doc.status === "Capitalized") {
			return [__("Capitalized", null, "Asset"), "grey", "status,=,Capitalized"];
		} else if (doc.status === "Scrapped") {
			return [__("Scrapped", null, "Asset"), "grey", "status,=,Scrapped"];
		} else if (doc.status === "In Maintenance") {
			return [__("In Maintenance", null, "Asset"), "orange", "status,=,In Maintenance"];
		} else if (doc.status === "Out of Order") {
			return [__("Out of Order", null, "Asset"), "grey", "status,=,Out of Order"];
		} else if (doc.status === "Issue") {
			return [__("Issue", null, "Asset"), "orange", "status,=,Issue"];
		} else if (doc.status === "Receipt") {
			return [__("Receipt", null, "Asset"), "green", "status,=,Receipt"];
		} else if (doc.status === "Submitted") {
			return [__("Submitted", null, "Asset"), "blue", "status,=,Submitted"];
		} else if (doc.status === "Draft" || doc.docstatus === 0) {
			return [__("Draft", null, "Asset"), "red", "status,=,Draft"];
		}
	},
	onload: function (me) {
		me.page.add_action_item(__("Make Asset Movement"), function () {
			const assets = me.get_checked_items();
			frappe.call({
				method: "erpnext.assets.doctype.asset.mapper.make_asset_movement",
				freeze: true,
				args: {
					assets: assets,
				},
				callback: function (r) {
					if (r.message) {
						var doc = frappe.model.sync(r.message)[0];
						frappe.set_route("Form", doc.doctype, doc.name);
					}
				},
			});
		});
	},
};
