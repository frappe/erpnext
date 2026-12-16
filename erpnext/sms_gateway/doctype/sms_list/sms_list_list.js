frappe.listview_settings["SMS List"] = {
	onload(listview) {
		const run = (method, label) => {
			const names = listview.get_checked_items(true);
			if (!names.length) return frappe.msgprint(__("Select at least one SMS."));
			frappe.call({
				method: "erpnext.sms_gateway.api." + method,
				args: { names: JSON.stringify(names) },
				freeze: true,
				callback(r) {
					const m = r.message || {};
					const done = (m.messages || m.cancelled || []).length;
					const skipped = (m.skipped || []).length;
					frappe.show_alert({
						message: __("{0}: {1} done, {2} skipped", [label, done, skipped]),
						indicator: skipped ? "orange" : "green",
					});
					listview.refresh();
				},
			});
		};
		listview.page.add_actions_menu_item(__("Resend SMS"), () => run("resend_sms", __("Resend")), false);
		listview.page.add_actions_menu_item(__("Cancel Sending"), () => {
			frappe.confirm(__("Cancel sending the selected waiting SMS?"), () => run("cancel_sms", __("Cancel")));
		}, false);
	},
};
