frappe.ui.form.on("Employee", {
	refresh(frm) {
		if (frm.is_new()) return;

		frm.add_custom_button(__("Push to WorkSight"), () => {
			frappe.call({
				method: "worksight_hrms.worksight_hrms.services.worksight_client.push_employee_to_worksight",
				args: { employee: frm.doc.name },
				freeze: true,
				freeze_message: __("Syncing employee to WorkSight..."),
				callback(r) {
					frappe.show_alert({
						message: __("Employee pushed to WorkSight"),
						indicator: "green",
					});
					if (r.message) {
						frm.reload_doc();
					}
				},
			});
		}, __("WorkSight"));

		frm.add_custom_button(__("Issue Face Enrolment Link"), () => {
			frappe.call({
				method: "worksight_hrms.worksight_hrms.services.worksight_client.issue_face_enrolment_link",
				args: { employee: frm.doc.name },
				freeze: true,
				freeze_message: __("Generating one-time face enrolment link..."),
				callback(r) {
					const data = r.message || {};
					const linkUrl = data.url || data.enrolmentUrl || data.link || "";
					const body = linkUrl
						? `<p>${__("Share this one-time phone face enrolment link with the employee:")}</p><p><a href="${frappe.utils.escape_html(linkUrl)}" target="_blank" rel="noopener">${frappe.utils.escape_html(linkUrl)}</a></p>`
						: `<pre>${frappe.utils.escape_html(JSON.stringify(data, null, 2))}</pre>`;
					frappe.msgprint({
						title: __("WorkSight Face Enrolment Link"),
						indicator: "green",
						message: body,
					});
				},
			});
		}, __("WorkSight"));

		frm.add_custom_button(__("Manual Check-In"), () => {
			frappe.prompt(
				[{ fieldname: "at", fieldtype: "Datetime", label: __("Timestamp (Leave blank for now)") }],
				(values) => {
					frappe.call({
						method: "worksight_hrms.worksight_hrms.services.worksight_client.manual_check_in",
						args: { employee: frm.doc.name, at: values.at || undefined },
						freeze: true,
						callback() {
							frappe.show_alert({ message: __("Manual check-in sent to WorkSight"), indicator: "green" });
						},
					});
				},
				__("WorkSight Manual Check-In"),
				__("Check In")
			);
		}, __("WorkSight"));

		frm.add_custom_button(__("Manual Check-Out"), () => {
			frappe.prompt(
				[{ fieldname: "at", fieldtype: "Datetime", label: __("Timestamp (Leave blank for now)") }],
				(values) => {
					frappe.call({
						method: "worksight_hrms.worksight_hrms.services.worksight_client.manual_check_out",
						args: { employee: frm.doc.name, at: values.at || undefined },
						freeze: true,
						callback() {
							frappe.show_alert({ message: __("Manual check-out sent to WorkSight"), indicator: "green" });
						},
					});
				},
				__("WorkSight Manual Check-Out"),
				__("Check Out")
			);
		}, __("WorkSight"));
	},
});
