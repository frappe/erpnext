// Copyright (c) 2016, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Stock Settings", {
	refresh: function (frm) {
		if (!frm.naming_controller) frm.naming_controller = new frappe.ui.NamingSeriesController(frm);
		const item_display = frm.doc.item_naming_by === "Naming Series";

		frm.set_df_property("naming_series_details", "hidden", !item_display);
		frm.set_df_property("configure", "hidden", !item_display);

		if (item_display) {
			frm.naming_controller.load_master_series("Item", "naming_series_details");
		} else {
			frm.doc.naming_series_details = "";
		}

		toggle_serial_and_batch_naming_series(frm);

		frm.naming_controller.render_table("transaction_naming_html", get_transactions(frm));
	},

	item_naming_by(frm) {
		const display = frm.doc.item_naming_by === "Naming Series";
		frm.set_df_property("naming_series_details", "hidden", !display);
		frm.set_df_property("configure", "hidden", !display);

		if (display) {
			frm.naming_controller.load_master_series("Item", "naming_series_details");
		} else {
			frm.doc.naming_series_details = "";
			frm.refresh_field("naming_series_details");
		}

		frm.naming_controller.render_table("transaction_naming_html", get_transactions(frm));
	},

	set_serial_and_batch_bundle_naming_based_on_naming_series(frm) {
		toggle_serial_and_batch_naming_series(frm);
	},

	enable_serial_no(frm) {
		toggle_serial_and_batch_naming_series(frm);
	},

	enable_batch(frm) {
		toggle_serial_and_batch_naming_series(frm);
	},

	configure(frm) {
		configure_naming_series(frm, "Item", "naming_series_details");
	},

	configure_series(frm) {
		configure_naming_series(frm, "Inventory Bundle", "naming_series_preview");
	},

	before_save(frm) {
		return confirm_tracking_settings(frm);
	},

	after_save(frm) {
		// user_defaults are loaded at boot, so reload to apply the changed setting across forms
		if (get_changed_tracking_settings(frm).length) {
			window.location.reload();
		}
	},

	use_serial_batch_fields(frm) {
		if (frm.doc.use_serial_batch_fields && !frm.doc.disable_serial_no_and_batch_selector) {
			frm.set_value("disable_serial_no_and_batch_selector", 1);
		}
	},

	disable_serial_no_and_batch_selector(frm) {
		if (!frm.doc.disable_serial_no_and_batch_selector && frm.doc.use_serial_batch_fields) {
			frm.set_value("disable_serial_no_and_batch_selector", 1);
			frappe.msgprint(
				__("Serial No and Batch Selector cannot be used when Use Serial / Batch Fields is enabled.")
			);
		}
	},

	allow_negative_stock: function (frm) {
		erpnext.utils.confirm_negative_stock(frm);
	},
	auto_insert_price_list_rate_if_missing(frm) {
		if (!frm.doc.auto_insert_price_list_rate_if_missing) return;

		frm.set_value(
			"update_price_list_based_on",
			cint(frappe.defaults.get_default("editable_price_list_rate")) ? "Price List Rate" : "Rate"
		);
	},
	update_price_list_based_on(frm) {
		if (
			frm.doc.update_price_list_based_on === "Price List Rate" &&
			!cint(frappe.defaults.get_default("editable_price_list_rate"))
		) {
			const dialog = frappe.warn(
				__("Incompatible Setting Detected"),
				__(
					"<p>Price List Rate has not been set as editable in Selling Settings. In this scenario, setting <strong>Update Price List Based On</strong> to <strong>Price List Rate</strong> will prevent auto-updation of Item Price.</p>Are you sure you want to continue?"
				)
			);
			dialog.set_secondary_action(() => {
				frm.set_value("update_price_list_based_on", "Rate");
				dialog.hide();
			});
			return;
		}
	},
});

function toggle_serial_and_batch_naming_series(frm) {
	const display =
		(frm.doc.enable_serial_no || frm.doc.enable_batch) &&
		frm.doc.set_serial_and_batch_bundle_naming_based_on_naming_series;

	frm.set_df_property("naming_series_preview", "hidden", !display);
	frm.set_df_property("configure_series", "hidden", !display);

	if (display) {
		frm.naming_controller.load_master_series("Inventory Bundle", "naming_series_preview");
	} else {
		frm.doc.naming_series_preview = "";
		frm.refresh_field("naming_series_preview");
	}
}

function get_transactions(frm) {
	const transactions = [
		{ label: __("Item"), doctype: "Item" },
		{ label: __("Stock Entry"), doctype: "Stock Entry" },
		{ label: __("Purchase Receipt"), doctype: "Purchase Receipt" },
		{ label: __("Delivery Note"), doctype: "Delivery Note" },
		{ label: __("Material Request"), doctype: "Material Request" },
		{ label: __("Pick List"), doctype: "Pick List" },
		{ label: __("Stock Reconciliation"), doctype: "Stock Reconciliation" },
		{ label: __("Inventory Bundle"), doctype: "Inventory Bundle" },
	];

	if (frm.doc.item_naming_by !== "Naming Series") {
		return transactions.filter((t) => t.doctype !== "Item");
	}

	return transactions;
}

function configure_naming_series(frm, doctype, fieldname) {
	frm.naming_controller.show_naming_series_dialog(doctype, ({ naming_series_options }) => {
		frm.doc[fieldname] = naming_series_options;
		frm.refresh_field(fieldname);
	});
}

const TRACKING_SETTINGS = [
	"enable_serial_no",
	"enable_batch",
	"enable_rack_and_bin",
	"enable_inventory_dimensions",
];

function get_changed_tracking_settings(frm) {
	return TRACKING_SETTINGS.filter((field) => cint(frappe.user_defaults?.[field]) !== cint(frm.doc[field]));
}

function confirm_tracking_settings(frm) {
	const enabled = get_changed_tracking_settings(frm).filter((field) => cint(frm.doc[field]));
	if (!enabled.length) return;

	const names = {
		enable_serial_no: __("Serial No"),
		enable_batch: __("Batch"),
		enable_rack_and_bin: __("Rack and Bin"),
		enable_inventory_dimensions: __("Inventory Dimensions"),
	};
	const tracking = frappe.utils.comma_and(enabled.map((field) => names[field]));
	const message = [
		__("After you save, the system prepares your stock data for {0} in the background.", [
			tracking.bold(),
		]),
		__(
			"If you have a lot of stock data, this can take several minutes, and stock transactions can be slow or wait until it is complete. We recommend that you do this outside working hours."
		),
	].join("<br><br>");

	return new Promise((resolve) => {
		const dialog = frappe.confirm(
			message,
			resolve,
			() => {
				frappe.validated = false;
				resolve();
			},
			__("Turn On"),
			__("Cancel")
		);
		dialog.set_title(__("Turn on {0}?", [tracking]));
	});
}
