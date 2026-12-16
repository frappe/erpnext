frappe.listview_settings["Quotation"] = {
	add_fields: [
		"customer_name",
		"base_grand_total",
		"status",
		"company",
		"currency",
		"valid_till",
		"is_active",
		"is_latest_revision",
	],

	onload: function (listview) {
		if (listview.page.fields_dict.quotation_to) {
			listview.page.fields_dict.quotation_to.get_query = function () {
				return {
					filters: {
						name: ["in", ["Customer", "Lead"]],
					},
				};
			};
		}

		if (frappe.model.can_create("Sales Order")) {
			listview.page.add_action_item(__("Sales Order"), () => {
				erpnext.bulk_transaction_processing.create(listview, "Quotation", "Sales Order");
			});
		}

		if (frappe.model.can_create("Sales Invoice")) {
			listview.page.add_action_item(__("Sales Invoice"), () => {
				erpnext.bulk_transaction_processing.create(listview, "Quotation", "Sales Invoice");
			});
		}
	},

	get_indicator: function (doc) {
		if (doc.status === "Lost") {
			return [__("Lost", null, "Quotation"), "gray", "status,=,Lost"];
		} else if (doc.docstatus === 1 && !doc.is_active) {
			return [__("Inactive", null, "Quotation"), "red", "is_active,=,0"];
		} else if (doc.status === "Open" && doc.is_latest_revision) {
			return [__("Latest", null, "Quotation"), "orange", "is_latest_revision,=,1"];
		} else if (doc.status === "Open") {
			return [__("Open", null, "Quotation"), "orange", "status,=,Open"];
		} else if (doc.status === "Partially Ordered") {
			return [__("Partially Ordered", null, "Quotation"), "yellow", "status,=,Partially Ordered"];
		} else if (doc.status === "Ordered") {
			return [__("Ordered", null, "Quotation"), "green", "status,=,Ordered"];
		} else if (doc.status === "Expired") {
			return [__("Expired", null, "Quotation"), "gray", "status,=,Expired"];
		}
	},
};
