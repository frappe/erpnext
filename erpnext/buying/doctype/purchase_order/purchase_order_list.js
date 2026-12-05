frappe.listview_settings["Purchase Order"] = {
	add_fields: [
		"base_grand_total",
		"company",
		"currency",
		"supplier",
		"supplier_name",
		"per_received",
		"per_billed",
		"status",
	],
	get_indicator: function (doc) {
		// Please do not add precision in the flt function
		if (doc.status === "Closed") {
			return [__("Closed", null, "Purchase Order"), "green", "status,=,Closed"];
		} else if (doc.status === "On Hold") {
			return [__("On Hold", null, "Purchase Order"), "orange", "status,=,On Hold"];
		} else if (doc.status === "Delivered") {
<<<<<<< HEAD
			return [__("Delivered"), "green", "status,=,Closed"];
=======
			return [__("Delivered", null, "Purchase Order"), "green", "status,=,Closed"];
		} else if (doc.advance_payment_status == "Initiated") {
			return [__("To Pay", null, "Purchase Order"), "gray", "advance_payment_status,=,Initiated"];
>>>>>>> 5cb0e84 (fix: pass DocType as translation context in list view indicators)
		} else if (flt(doc.per_received) < 100 && doc.status !== "Closed") {
			if (flt(doc.per_billed) < 100) {
				return [
					__("To Receive and Bill", null, "Purchase Order"),
					"orange",
					"per_received,<,100|per_billed,<,100|status,!=,Closed|docstatus,=,1",
				];
			} else {
				return [
					__("To Receive", null, "Purchase Order"),
					"orange",
					"per_received,<,100|per_billed,=,100|status,!=,Closed|docstatus,=,1",
				];
			}
		} else if (flt(doc.per_received) >= 100 && flt(doc.per_billed) < 100 && doc.status !== "Closed") {
			return [
				__("To Bill", null, "Purchase Order"),
				"orange",
				"per_received,=,100|per_billed,<,100|status,!=,Closed|docstatus,=,1",
			];
		} else if (flt(doc.per_received) >= 100 && flt(doc.per_billed) == 100 && doc.status !== "Closed") {
			return [
				__("Completed", null, "Purchase Order"),
				"green",
				"per_received,=,100|per_billed,=,100|status,!=,Closed|docstatus,=,1",
			];
		}
	},
	onload: function (listview) {
		var method = "erpnext.buying.doctype.purchase_order.purchase_order.close_or_unclose_purchase_orders";

		listview.page.add_menu_item(__("Close"), function () {
			listview.call_for_selected_items(method, { status: "Closed" });
		});

		listview.page.add_menu_item(__("Reopen"), function () {
			listview.call_for_selected_items(method, { status: "Submitted" });
		});

		if (frappe.model.can_create("Purchase Invoice")) {
			listview.page.add_action_item(__("Purchase Invoice"), () => {
				erpnext.bulk_transaction_processing.create(listview, "Purchase Order", "Purchase Invoice");
			});
		}

		if (frappe.model.can_create("Purchase Receipt")) {
			listview.page.add_action_item(__("Purchase Receipt"), () => {
				erpnext.bulk_transaction_processing.create(listview, "Purchase Order", "Purchase Receipt");
			});
		}

		if (frappe.model.can_create("Payment Entry")) {
			listview.page.add_action_item(__("Advance Payment"), () => {
				erpnext.bulk_transaction_processing.create(listview, "Purchase Order", "Payment Entry");
			});
		}
	},
};
