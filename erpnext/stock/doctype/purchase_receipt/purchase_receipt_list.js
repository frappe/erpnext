frappe.listview_settings["Purchase Receipt"] = {
	add_fields: [
		"quality_status",
		"supplier",
		"supplier_name",
		"base_grand_total",
		"is_subcontracted",
		"transporter_name",
		"is_return",
		"status",
		"per_billed",
		"currency",
	],
	get_indicator: function (doc) {
		const quality = erpnext.utils.get_quality_indicator(doc);
		if (quality) return quality;
		if (cint(doc.is_return) == 1 && doc.status == "Return") {
			return [__("Return", null, "Purchase Receipt"), "gray", "is_return,=,1"];
		} else if (doc.status === "Closed") {
			return [__("Closed", null, "Purchase Receipt"), "green", "status,=,Closed"];
		} else if (flt(doc.per_returned, 2) === 100) {
			return [
				__("Return Issued", null, "Purchase Receipt"),
				"grey",
				"per_returned,=,100|docstatus,=,1",
			];
		} else if (flt(doc.grand_total || doc.base_grand_total) !== 0 && flt(doc.per_billed, 2) == 0) {
			return [__("To Bill", null, "Purchase Receipt"), "orange", "per_billed,<,100|docstatus,=,1"];
		} else if (flt(doc.per_billed, 2) > 0 && flt(doc.per_billed, 2) < 100) {
			return [
				__("Partly Billed", null, "Purchase Receipt"),
				"yellow",
				"per_billed,<,100|docstatus,=,1",
			];
		} else if (flt(doc.grand_total) === 0 || flt(doc.per_billed, 2) >= 100) {
			return [__("Completed", null, "Purchase Receipt"), "green", "per_billed,>=,100|docstatus,=,1"];
		}
	},

	onload: function (listview) {
		listview.page.add_action_item(__("Purchase Invoice"), () => {
			erpnext.bulk_transaction_processing.create(listview, "Purchase Receipt", "Purchase Invoice");
		});
	},
};
