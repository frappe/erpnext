// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.ui.form.on("Quality Inspection", {
	before_load(frm) {
		return frm.trigger("set_serial_no_from_number");
	},

	onload(frm) {
		frm.trigger("set_default_company");
	},

	set_serial_no_from_number(frm) {
		const { item_code, item_serial_no: number } = frm.doc;
		if (!frm.is_new() || !item_code || !number) return;

		return frappe
			.xcall("erpnext.stock.doctype.serial_and_batch_bundle.api.get_serial_batch_scan", {
				item_code,
				number,
				doctype: "Serial No",
			})
			.then((record) => {
				frm.doc.item_serial_no = record?.name || number;
			})
			.catch(() => {});
	},

	set_default_company(frm) {
		if (frm.doc.docstatus === 0 && !frm.doc.company) {
			frm.set_value("company", frappe.defaults.get_default("company"));
		}
	},

	setup: function (frm) {
		frm.set_query("reference_name", function (doc) {
			let filters = { docstatus: ["!=", 2] };

			if (doc.company) {
				filters["company"] = doc.company;
			}

			return {
				filters: filters,
			};
		});

		frm.set_query("batch_no", function () {
			return {
				filters: {
					item: frm.doc.item_code,
				},
			};
		});

		// bundles are born from their inspection: only this inspection's own
		// bundles are selectable
		frm.set_query("reading_bundle", function (doc) {
			return {
				filters: {
					item_code: doc.item_code,
					quality_inspection: doc.name,
					docstatus: ["!=", 2],
				},
			};
		});

		// Serial No based on item_code
		frm.set_query("serial_no", function () {
			let filters = {};
			if (frm.doc.item_code) {
				filters = {
					item_code: frm.doc.item_code,
				};
			}
			return { filters: filters };
		});

		// item code based on GRN/DN
		frm.set_query("item_code", function (doc) {
			if (doc.reference_type && doc.reference_name) {
				return {
					query: "erpnext.stock.doctype.quality_inspection.quality_inspection.item_query",
					filters: {
						reference_doctype: doc.reference_type,
						reference_name: doc.reference_name,
						inspection_type: doc.inspection_type,
					},
				};
			}
		});
	},

	refresh: function (frm) {
		// Ignore cancellation of reference doctype on cancel all. The reading
		// bundle is frozen evidence — released by the server on cancel, not cancelled.
		frm.ignore_doctypes_on_cancel_all = [
			frm.doc.reference_type,
			"Serial and Batch Bundle",
			"Quality Inspection Reading Bundle",
		];
		frm.trigger("toggle_batch_and_serial_fields");
		frm.trigger("fetch_qty_under_inspection");

		// a bundle created from this inspection is born linked to it, with its
		// item, template and the full quantity under inspection
		frm.fields_dict.reading_bundle.get_route_options_for_new_doc = () => ({
			quality_inspection: frm.is_new() ? null : frm.doc.name,
			item_code: frm.doc.item_code,
			quality_inspection_template: frm.doc.quality_inspection_template,
			quantity: frm.__qty_under_inspection,
		});

		if (
			frm.doc.docstatus === 0 &&
			!frm.is_new() &&
			frm.doc.inspection_basis === "Each Quantity" &&
			!frm.doc.reading_bundle
		) {
			frm.add_custom_button(__("Create Reading Bundle"), () => {
				frappe.new_doc("Quality Inspection Reading Bundle", {
					quality_inspection: frm.doc.name,
					item_code: frm.doc.item_code,
					quality_inspection_template: frm.doc.quality_inspection_template,
					quantity: frm.__qty_under_inspection,
				});
			});
		}
	},

	fetch_qty_under_inspection(frm) {
		frm.__qty_under_inspection = null;
		if (!frm.doc.reference_name) {
			return;
		}
		frm.call({ doc: frm.doc, method: "get_qty_under_inspection" }).then((r) => {
			frm.__qty_under_inspection = r.message || null;
		});
	},

	toggle_batch_and_serial_fields(frm) {
		// only show batch / serial for items that are actually tracked that way
		if (!frm.doc.item_code) {
			frm.toggle_display(["batch_no", "serial_no"], false);
			return;
		}

		frappe.db.get_value("Item", frm.doc.item_code, ["has_batch_no", "has_serial_no"]).then((r) => {
			frm.toggle_display("batch_no", cint(r.message?.has_batch_no));
			frm.toggle_display("serial_no", cint(r.message?.has_serial_no));
		});
	},

	reference_name: function (frm) {
		frm.trigger("fetch_qty_under_inspection");
		// the lot dictates how it is inspected; the server re-derives on save
		if (frm.doc.reference_type === "Quality Control Lot" && frm.doc.reference_name) {
			frappe.db
				.get_value("Quality Control Lot", frm.doc.reference_name, "inspection_basis")
				.then((r) => {
					frm.set_value("inspection_basis", r.message?.inspection_basis || "Sample");
				});
		} else {
			frm.set_value("inspection_basis", "Sample");
		}
	},

	item_code: function (frm) {
		frm.trigger("toggle_batch_and_serial_fields");
		if (frm.doc.item_code && !frm.doc.quality_inspection_template) {
			return frm.call({
				method: "get_quality_inspection_template",
				doc: frm.doc,
				callback: function () {
					refresh_field(["quality_inspection_template", "readings"]);
				},
			});
		}
	},

	quality_inspection_template: function (frm) {
		if (frm.doc.quality_inspection_template) {
			return frm.call({
				method: "get_item_specification_details",
				doc: frm.doc,
				callback: function () {
					refresh_field("readings");
				},
			});
		}
	},
});
