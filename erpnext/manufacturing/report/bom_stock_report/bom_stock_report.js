frappe.query_reports["BOM Stock Report"] = {
	filters: [
		{
			fieldname: "bom",
			label: __("BOM"),
			fieldtype: "Link",
			options: "BOM",
			reqd: 1,
		},
		{
			fieldname: "warehouse",
			label: __("Warehouse"),
			fieldtype: "Link",
			options: "Warehouse",
			reqd: 1,
		},
		{
			fieldname: "show_exploded_view",
			label: __("Show exploded view"),
			fieldtype: "Check",
		},
		{
			fieldname: "qty_to_produce",
			label: __("Quantity to Produce"),
			fieldtype: "Int",
			default: "1",
		},
	],
	formatter: function (value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);

		if (column.id == "item") {
			const color = data["in_stock_qty"] >= data["required_qty"] ? "green" : "red";
			const route = frappe.utils.get_form_link("Item", data["item"]);
			const item_code = frappe.utils.escape_html(data["item"]);
			value = `<a style="color: ${color}" href="${route}" data-doctype="Item">${item_code}</a>`;
		}
		return value;
	},
};
