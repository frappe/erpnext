frappe.listview_settings["Invoice Discounting"] = {
	add_fields: ["status"],
	get_indicator: function (doc) {
		if (doc.status == "Draft") {
			return [__("Draft", null, "Invoice Discounting"), "red", "status,=,Draft"];
		} else if (doc.status == "Sanctioned") {
			return [__("Sanctioned", null, "Invoice Discounting"), "green", "status,=,Sanctioned"];
		} else if (doc.status == "Disbursed") {
			return [__("Disbursed", null, "Invoice Discounting"), "blue", "status,=,Disbursed"];
		} else if (doc.status == "Settled") {
<<<<<<< HEAD
			return [__("Settled"), "orange", "status,=,Settled"];
		} else if (doc.status == "Canceled") {
			return [__("Canceled"), "red", "status,=,Canceled"];
=======
			return [__("Settled", null, "Invoice Discounting"), "orange", "status,=,Settled"];
		} else if (doc.status == "Cancelled") {
			return [__("Cancelled", null, "Invoice Discounting"), "red", "status,=,Cancelled"];
>>>>>>> 5cb0e84 (fix: pass DocType as translation context in list view indicators)
		}
	},
};
