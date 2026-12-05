frappe.listview_settings["Supplier Quotation"] = {
	add_fields: ["supplier", "base_grand_total", "status", "company", "currency"],
	get_indicator: function (doc) {
<<<<<<< HEAD
		if (doc.status === "Ordered") {
			return [__("Ordered"), "green", "status,=,Ordered"];
		} else if (doc.status === "Rejected") {
			return [__("Lost"), "gray", "status,=,Lost"];
=======
		if (doc.status === "Submitted") {
			return [__("Submitted", null, "Supplier Quotation"), "blue", "status,=,Submitted"];
		} else if (doc.status === "Partially Ordered") {
			return [
				__("Partially Ordered", null, "Supplier Quotation"),
				"yellow",
				"status,=,Partially Ordered",
			];
		} else if (doc.status === "Ordered") {
			return [__("Ordered", null, "Supplier Quotation"), "green", "status,=,Ordered"];
>>>>>>> 5cb0e84 (fix: pass DocType as translation context in list view indicators)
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
