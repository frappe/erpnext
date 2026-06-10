frappe.listview_settings["Delivery Note"] = {
	add_fields: [
		"quality_status",
		"customer",
		"customer_name",
		"base_grand_total",
		"per_installed",
		"per_billed",
		"transporter_name",
		"grand_total",
		"is_return",
		"status",
		"currency",
	],
	get_indicator: function (doc) {
		const quality = erpnext.utils.get_quality_indicator(doc);
		if (quality) return quality;
		if (cint(doc.is_return) == 1 && doc.status == "Return") {
			return [__("Return", null, "Delivery Note"), "gray", "is_return,=,1"];
		} else if (doc.status === "Closed") {
			return [__("Closed", null, "Delivery Note"), "green", "status,=,Closed"];
		} else if (doc.status === "Return Issued") {
			return [__("Return Issued", null, "Delivery Note"), "grey", "status,=,Return Issued"];
		} else if (flt(doc.per_billed) == 0) {
			return [__("To Bill", null, "Delivery Note"), "orange", "status,=,To Bill"];
		} else if (flt(doc.per_billed, 2) > 0 && flt(doc.per_billed, 2) < 100) {
			return [__("Partially Billed", null, "Delivery Note"), "yellow", "status,=,Partially Billed"];
		} else if (flt(doc.per_billed, 2) === 100) {
			return [__("Completed", null, "Delivery Note"), "green", "status,=,Completed"];
		}
	},
	onload: function (doclist) {
		const action = async () => {
			const docnames = doclist.get_checked_items(true);

			if (docnames.length > 0) {
				await frappe.model.with_doctype("Delivery Trip");
				const target_doc = frappe.model.get_new_doc("Delivery Trip");
				const { message } = await frappe.db.get_value("Delivery Note", docnames[0], "company");
				target_doc.company = message.company;

				frappe.call({
					type: "POST",
					method: "frappe.model.mapper.map_docs",
					args: {
						method: "erpnext.stock.doctype.delivery_note.mapper.make_delivery_trip",
						source_names: docnames,
						target_doc: target_doc,
					},
					callback: function (r) {
						if (!r.exc) {
							frappe.model.sync(r.message);
							frappe.set_route("Form", r.message.doctype, r.message.name);
						}
					},
				});
			}
		};

		if (frappe.model.can_create("Delivery Trip")) {
			doclist.page.add_action_item(__("Create Delivery Trip"), action);
		}

		if (frappe.model.can_create("Sales Invoice")) {
			doclist.page.add_action_item(__("Sales Invoice"), () => {
				erpnext.bulk_transaction_processing.create(doclist, "Delivery Note", "Sales Invoice");
			});
		}

		if (frappe.model.can_create("Packing Slip")) {
			doclist.page.add_action_item(__("Packaging Slip From Delivery Note"), () => {
				erpnext.bulk_transaction_processing.create(doclist, "Delivery Note", "Packing Slip");
			});
		}
	},
};
