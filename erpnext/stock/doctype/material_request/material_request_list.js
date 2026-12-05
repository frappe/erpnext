frappe.listview_settings["Material Request"] = {
	add_fields: ["material_request_type", "status", "per_ordered", "per_received", "transfer_status"],
	get_indicator: function (doc) {
		var precision = frappe.defaults.get_default("float_precision");
		if (doc.status == "Stopped") {
			return [__("Stopped", null, "Material Request"), "red", "status,=,Stopped"];
		} else if (doc.transfer_status && doc.docstatus != 2) {
			if (doc.transfer_status == "Not Started") {
				return [
					__("Not Started", null, "Material Request"),
					"orange",
					"transfer_status,=,Not Started",
				];
			} else if (doc.transfer_status == "In Transit") {
				return [__("In Transit", null, "Material Request"), "yellow", "transfer_status,=,In Transit"];
			} else if (doc.transfer_status == "Completed") {
				if (doc.status == "Transferred") {
					return [
						__("Completed", null, "Material Request"),
						"green",
						"transfer_status,=,Completed",
					];
				} else {
					return [
						__("Partially Received", null, "Material Request"),
						"yellow",
						"per_ordered,<,100",
					];
				}
			}
		} else if (doc.docstatus == 1 && flt(doc.per_ordered, precision) == 0) {
			return [__("Pending", null, "Material Request"), "orange", "per_ordered,=,0|docstatus,=,1"];
		} else if (
			doc.docstatus == 1 &&
			flt(doc.per_ordered, precision) < 100 &&
			doc.material_request_type == "Material Transfer"
		) {
			return [__("Partially Received", null, "Material Request"), "yellow", "per_ordered,<,100"];
		} else if (doc.docstatus == 1 && flt(doc.per_ordered, precision) < 100) {
			return [__("Partially Ordered", null, "Material Request"), "yellow", "per_ordered,<,100"];
		} else if (doc.docstatus == 1 && flt(doc.per_ordered, precision) == 100) {
			if (
				doc.material_request_type == "Purchase" &&
				flt(doc.per_received, precision) < 100 &&
				flt(doc.per_received, precision) > 0
			) {
				return [__("Partially Received", null, "Material Request"), "yellow", "per_received,<,100"];
			} else if (doc.material_request_type == "Purchase" && flt(doc.per_received, precision) == 100) {
				return [__("Received", null, "Material Request"), "green", "per_received,=,100"];
			} else if (["Purchase", "Manufacture", "Subcontracting"].includes(doc.material_request_type)) {
				return [__("Ordered", null, "Material Request"), "green", "per_ordered,=,100"];
			} else if (doc.material_request_type == "Material Transfer") {
<<<<<<< HEAD
				return [__("Transfered"), "green", "per_ordered,=,100"];
=======
				return [__("Transferred", null, "Material Request"), "green", "per_ordered,=,100"];
>>>>>>> 5cb0e84 (fix: pass DocType as translation context in list view indicators)
			} else if (doc.material_request_type == "Material Issue") {
				return [__("Issued", null, "Material Request"), "green", "per_ordered,=,100"];
			} else if (doc.material_request_type == "Customer Provided") {
				return [__("Received", null, "Material Request"), "green", "per_ordered,=,100"];
			}
		}
	},
};
