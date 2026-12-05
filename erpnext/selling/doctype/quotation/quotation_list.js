frappe.listview_settings["Quotation"] = {
	add_fields: ["customer_name", "base_grand_total", "status", "company", "currency", "valid_till"],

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
<<<<<<< HEAD
		if (doc.status === "Open") {
			return [__("Open"), "orange", "status,=,Open"];
=======
		if (doc.status === "Lost") {
			return [__("Lost", null, "Quotation"), "gray", "status,=,Lost"];
		} else if (doc.docstatus === 1 && !doc.is_active) {
			return [__("Inactive", null, "Quotation"), "red", "is_active,=,0"];
		} else if (doc.status === "Open" && doc.is_latest_revision) {
			return [__("Latest", null, "Quotation"), "orange", "is_latest_revision,=,1"];
		} else if (doc.status === "Open") {
			return [__("Open", null, "Quotation"), "orange", "status,=,Open"];
>>>>>>> 5cb0e84 (fix: pass DocType as translation context in list view indicators)
		} else if (doc.status === "Partially Ordered") {
			return [__("Partially Ordered", null, "Quotation"), "yellow", "status,=,Partially Ordered"];
		} else if (doc.status === "Ordered") {
<<<<<<< HEAD
			return [__("Ordered"), "green", "status,=,Ordered"];
		} else if (doc.status === "Lost") {
			return [__("Lost"), "gray", "status,=,Lost"];
=======
			return [__("Ordered", null, "Quotation"), "green", "status,=,Ordered"];
>>>>>>> 5cb0e84 (fix: pass DocType as translation context in list view indicators)
		} else if (doc.status === "Expired") {
			return [__("Expired", null, "Quotation"), "gray", "status,=,Expired"];
		}
	},
};
