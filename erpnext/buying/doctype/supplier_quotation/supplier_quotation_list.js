frappe.listview_settings["Supplier Quotation"] = {
	add_fields: ["supplier", "base_grand_total", "status", "company", "currency"],
	get_indicator: function (doc) {
		if (doc.status === "Ordered") {
			return [__("Ordered", null, "Supplier Quotation"), "green", "status,=,Ordered"];
		} else if (doc.status === "Rejected") {
			return [__("Lost", null, "Supplier Quotation"), "gray", "status,=,Lost"];
		} else if (doc.status === "Expired") {
			return [__("Expired", null, "Supplier Quotation"), "gray", "status,=,Expired"];
		}
	},

	onload: function (listview) {
		if (frappe.model.can_create("Purchase Order")) {
			listview.page.add_action_item(__("Purchase Order"), () => {
				erpnext.bulk_transaction_processing.create(listview, "Supplier Quotation", "Purchase Order");
			});
		}
	},
};
