frappe.listview_settings["Timesheet"] = {
	add_fields: ["status", "total_hours", "start_date", "end_date"],
	get_indicator: function (doc) {
		if (doc.status == "Partially Billed") {
			return [__("Partially Billed", null, "Timesheet"), "orange", "status,=," + "Partially Billed"];
		}

		if (doc.status == "Billed") {
			return [__("Billed", null, "Timesheet"), "green", "status,=," + "Billed"];
		}

		if (doc.status == "Payslip") {
			return [__("Payslip", null, "Timesheet"), "green", "status,=," + "Payslip"];
		}

		if (doc.status == "Completed") {
			return [__("Completed", null, "Timesheet"), "green", "status,=," + "Completed"];
		}
	},
};
