const ENTRY_TYPE_COLORS = {
	Earn: "green",
	Opening: "blue",
	Redeem: "orange",
	"Earn Reversal": "yellow",
	"Redeem Reversal": "cyan",
	Adjustment: "purple",
	Expiry: "gray",
};

frappe.listview_settings["Loyalty Point Entry"] = {
	add_fields: ["entry_type", "is_cancelled"],

	get_indicator(doc) {
		if (doc.is_cancelled) {
			return [__("Cancelled"), "red", "is_cancelled,=,1"];
		}

		const color = ENTRY_TYPE_COLORS[doc.entry_type] || "gray";
		return [__(doc.entry_type), color, `entry_type,=,${doc.entry_type}|is_cancelled,=,0`];
	},

	onload(listview) {
		if (!frappe.model.can_create("Loyalty Point Adjustment")) return;

		listview.page.add_inner_button(__("Adjust Points"), () => {
			const customer = listview.filter_area
				.get()
				.find(([, fieldname, condition]) => fieldname === "customer" && condition === "=");
			frappe.new_doc("Loyalty Point Adjustment", customer ? { customer: customer[3] } : {});
		});
	},
};
