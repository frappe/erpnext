frappe.listview_settings["Stock Entry"] = {
	add_fields: [
		"from_warehouse",
		"to_warehouse",
		"purpose",
		"work_order",
		"bom_no",
		"is_return",
		"add_to_transit",
		"per_transferred",
	],
	get_indicator: function (doc) {
		if (doc.is_return === 1 && doc.purpose === "Material Transfer for Manufacture") {
			return [
				__("Material Returned from WIP", null, "Stock Entry"),
				"orange",
				"is_return,=,1|purpose,=,Material Transfer for Manufacture|docstatus,<,2",
			];
		} else if (doc.docstatus === 0) {
			return [__("Draft", null, "Stock Entry"), "red", "docstatus,=,0"];
		} else if (
			doc.docstatus === 1 &&
			doc.add_to_transit === 1 &&
			doc.purpose === "Material Transfer" &&
			doc.per_transferred < 100
		) {
			return [
				__("In Transit", null, "Stock Entry"),
				"yellow",
				"docstatus,=,1|add_to_transit,=,1|purpose,=,Material Transfer|per_transferred,<,100",
			];
		} else if (doc.purpose === "Send to Warehouse" && doc.per_transferred < 100) {
			// not delivered & overdue
			return [__("Goods In Transit", null, "Stock Entry"), "grey", "per_transferred,<,100"];
		} else if (doc.purpose === "Send to Warehouse" && doc.per_transferred === 100) {
			return [__("Goods Transferred", null, "Stock Entry"), "green", "per_transferred,=,100"];
		} else if (doc.docstatus === 2) {
<<<<<<< HEAD
			return [__("Canceled"), "red", "docstatus,=,2"];
=======
			return [__("Cancelled", null, "Stock Entry"), "red", "docstatus,=,2"];
>>>>>>> 5cb0e84 (fix: pass DocType as translation context in list view indicators)
		} else {
			return [__("Submitted", null, "Stock Entry"), "blue", "docstatus,=,1"];
		}
	},
	column_render: {
		from_warehouse: function (doc) {
			var html = "";
			if (doc.from_warehouse) {
				html +=
					'<span class="filterable h6"\
					data-filter="from_warehouse,=,' +
					doc.from_warehouse +
					'">' +
					doc.from_warehouse +
					" </span>";
			}
			// if(doc.from_warehouse || doc.to_warehouse) {
			// 	html += '<i class="fa fa-arrow-right text-muted"></i> ';
			// }
			if (doc.to_warehouse) {
				html +=
					'<span class="filterable h6"\
				data-filter="to_warehouse,=,' +
					doc.to_warehouse +
					'">' +
					doc.to_warehouse +
					"</span>";
			}
			return html;
		},
	},
};
