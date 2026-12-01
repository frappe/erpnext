function ensureSaved(frm) {
	if (!frm.is_dirty()) {
		return Promise.resolve();
	}
	return frm.save();
}

function callWorkSightAction(frm, opts) {
	return ensureSaved(frm).then(() => {
		return frappe.call({
			method: opts.method,
			args: opts.args || {},
			freeze: true,
			freeze_message: opts.freezeMessage || __("Working..."),
			callback(r) {
				if (opts.reload) {
					frm.reload_doc();
				}
				if (opts.onSuccess) {
					opts.onSuccess(r.message);
				}
			},
		});
	});
}

function formatPresenceHtml(data) {
	const esc = frappe.utils.escape_html;
	const rows = Array.isArray(data?.employees)
		? data.employees
		: Array.isArray(data?.data)
			? data.data
			: [];
	const counts = { IN_OFFICE: 0, AWAY: 0, NOT_SEEN_TODAY: 0 };
	for (const row of rows) {
		const status = row.status || row.presenceStatus || "NOT_SEEN_TODAY";
		if (Object.prototype.hasOwnProperty.call(counts, status)) {
			counts[status] += 1;
		}
	}

	const summary = `
		<p>
			<strong>${__("In Office")}:</strong> ${counts.IN_OFFICE} &nbsp;|&nbsp;
			<strong>${__("Away")}:</strong> ${counts.AWAY} &nbsp;|&nbsp;
			<strong>${__("Not Seen Today")}:</strong> ${counts.NOT_SEEN_TODAY}
		</p>
	`;

	if (!rows.length) {
		return summary + `<pre>${esc(JSON.stringify(data || {}, null, 2))}</pre>`;
	}

	const bodyRows = rows
		.map((row) => {
			const code = esc(String(row.employeeCode || row.code || ""));
			const name = esc(String(row.fullName || row.name || ""));
			const status = esc(String(row.status || row.presenceStatus || ""));
			const lastSeen = esc(String(row.lastSeenAt || row.lastSeen || row.checkedInAt || "-"));
			return `<tr><td>${code}</td><td>${name}</td><td>${status}</td><td>${lastSeen}</td></tr>`;
		})
		.join("");

	return (
		summary +
		`<div style="max-height: 360px; overflow-y: auto;">
			<table class="table table-bordered table-condensed">
				<thead><tr><th>${__("Code")}</th><th>${__("Employee")}</th><th>${__("Status")}</th><th>${__("Last Seen")}</th></tr></thead>
				<tbody>${bodyRows}</tbody>
			</table>
		</div>`
	);
}

function formatDeliveriesHtml(deliveries) {
	const esc = frappe.utils.escape_html;
	const rows = Array.isArray(deliveries) ? deliveries : deliveries?.data || [];
	if (!rows.length) {
		return `<p>${__("No webhook deliveries recorded yet.")}</p>`;
	}

	const bodyRows = rows
		.map((d) => {
			const event = esc(String(d.event || d.eventType || "-"));
			const status = esc(String(d.status || (d.success ? "DELIVERED" : "FAILED")));
			const code = esc(String(d.responseCode ?? d.httpStatus ?? "-"));
			const at = esc(String(d.createdAt || d.attemptedAt || "-"));
			return `<tr><td>${event}</td><td>${status}</td><td>${code}</td><td>${at}</td></tr>`;
		})
		.join("");

	return `
		<div style="max-height: 360px; overflow-y: auto;">
			<table class="table table-bordered table-condensed">
				<thead><tr><th>${__("Event")}</th><th>${__("Status")}</th><th>${__("HTTP")}</th><th>${__("Attempted At")}</th></tr></thead>
				<tbody>${bodyRows}</tbody>
			</table>
		</div>
	`;
}

frappe.ui.form.on("WorkSight Settings", {
	refresh(frm) {
		if (!frm.doc.api_key && !frm.doc.webhook_secret) {
			frm.set_intro(
				__(
					"Enter your WorkSight API Key and Default Company, save, then use Actions to register a live webhook or run an initial sync."
				),
				"blue"
			);
		} else {
			frm.set_intro("");
		}

		frm.add_custom_button(
			__("Sync All"),
			() => {
				const today = frappe.datetime.get_today();
				const weekAgo = frappe.datetime.add_days(today, -7);
				frappe.prompt(
					[
						{ fieldname: "from_date", fieldtype: "Date", label: __("From Date"), default: weekAgo, reqd: 1 },
						{ fieldname: "to_date", fieldtype: "Date", label: __("To Date"), default: today, reqd: 1 },
						{
							fieldname: "process_auto_attendance",
							fieldtype: "Check",
							label: __("Run Shift Auto Attendance"),
							default: 1,
						},
						{
							fieldname: "finalize_today",
							fieldtype: "Check",
							label: __("Include Today in Auto Attendance"),
							default: 0,
						},
					],
					(values) => {
						callWorkSightAction(frm, {
							method: "worksight_hrms.worksight_hrms.services.worksight_client.sync_all",
							args: {
								from_date: values.from_date,
								to_date: values.to_date,
								process_auto_attendance: values.process_auto_attendance ? 1 : 0,
								finalize_today: values.finalize_today ? 1 : 0,
							},
							freezeMessage: __("Syncing schedules, employees, attendance, and timesheets..."),
							reload: true,
							onSuccess(data) {
								frappe.msgprint({
									title: __("WorkSight Sync Complete"),
									indicator: "green",
									message: `<pre>${frappe.utils.escape_html(JSON.stringify(data || {}, null, 2))}</pre>`,
								});
							},
						});
					},
					__("Sync All from WorkSight"),
					__("Run Sync")
				);
			},
			__("Actions")
		);

		frm.add_custom_button(
			__("Sync Timesheets"),
			() => {
				const today = frappe.datetime.get_today();
				const weekAgo = frappe.datetime.add_days(today, -7);
				frappe.prompt(
					[
						{ fieldname: "from_date", fieldtype: "Date", label: __("From Date"), default: weekAgo, reqd: 1 },
						{ fieldname: "to_date", fieldtype: "Date", label: __("To Date"), default: today, reqd: 1 },
						{ fieldname: "employee_code", fieldtype: "Data", label: __("Employee Code (Optional)") },
					],
					(values) => {
						callWorkSightAction(frm, {
							method: "worksight_hrms.worksight_hrms.services.worksight_client.sync_timesheets",
							args: {
								from_date: values.from_date,
								to_date: values.to_date,
								employee_code: values.employee_code || undefined,
							},
							freezeMessage: __("Syncing WorkSight daily timesheets..."),
							onSuccess(data) {
								frappe.msgprint({
									title: __("Timesheet Sync Complete"),
									indicator: "green",
									message: `<pre>${frappe.utils.escape_html(JSON.stringify(data || {}, null, 2))}</pre>`,
								});
							},
						});
					},
					__("Sync WorkSight Timesheets"),
					__("Sync")
				);
			},
			__("Actions")
		);

		frm.add_custom_button(
			__("Register Live Webhook"),
			() => {
				const defaultUrl =
					frm.doc.public_webhook_url ||
					(window.location.origin.startsWith("https://")
						? `${window.location.origin}/api/method/worksight_hrms.api.webhook.receive_checkin`
						: "");
				frappe.prompt(
					[
						{
							fieldname: "public_url",
							fieldtype: "Data",
							label: __("Public HTTPS Webhook URL"),
							default: defaultUrl,
							reqd: 1,
						},
						{
							fieldname: "away_after_min",
							fieldtype: "Int",
							label: __("Away Threshold (Minutes)"),
							default: frm.doc.away_after_minutes || 15,
						},
					],
					(values) => {
						callWorkSightAction(frm, {
							method: "worksight_hrms.worksight_hrms.services.worksight_client.register_worksight_webhook",
							args: {
								public_url: values.public_url,
								away_after_min: values.away_after_min,
							},
							freezeMessage: __("Registering live webhook with WorkSight..."),
							reload: true,
							onSuccess(data) {
								frappe.msgprint({
									title: __("WorkSight Webhook Registered"),
									indicator: "green",
									message: `<pre>${frappe.utils.escape_html(JSON.stringify(data || {}, null, 2))}</pre>`,
								});
							},
						});
					},
					__("Register Live Webhook"),
					__("Register")
				);
			},
			__("Actions")
		);

		frm.add_custom_button(
			__("Test Webhook Delivery"),
			() => {
				callWorkSightAction(frm, {
					method: "worksight_hrms.worksight_hrms.services.worksight_client.test_worksight_webhook",
					freezeMessage: __("Sending WorkSight test webhook ping..."),
					onSuccess(data) {
						frappe.msgprint({
							title: __("Webhook Test Delivery"),
							indicator: "green",
							message: `<pre>${frappe.utils.escape_html(JSON.stringify(data || {}, null, 2))}</pre>`,
						});
					},
				});
			},
			__("Actions")
		);

		frm.add_custom_button(
			__("View Webhook Deliveries"),
			() => {
				callWorkSightAction(frm, {
					method: "worksight_hrms.worksight_hrms.services.worksight_client.get_webhook_deliveries",
					args: { limit: 25 },
					freezeMessage: __("Fetching recent webhook deliveries..."),
					onSuccess(data) {
						frappe.msgprint({
							title: __("Recent Webhook Deliveries"),
							indicator: "blue",
							message: formatDeliveriesHtml(data),
						});
					},
				});
			},
			__("Actions")
		);

		frm.add_custom_button(
			__("Live Office Presence"),
			() => {
				callWorkSightAction(frm, {
					method: "worksight_hrms.worksight_hrms.services.worksight_client.get_live_presence",
					args: { away_after_min: frm.doc.away_after_minutes || 15 },
					freezeMessage: __("Fetching live office presence from WorkSight..."),
					onSuccess(data) {
						frappe.msgprint({
							title: __("Live Office Presence"),
							indicator: "blue",
							message: formatPresenceHtml(data),
						});
					},
				});
			},
			__("Actions")
		);

		frm.add_custom_button(
			__("Sync Payroll Inputs"),
			() => {
				const today = frappe.datetime.get_today();
				const monthStart = frappe.datetime.month_start(today);
				frappe.prompt(
					[
						{ fieldname: "from_date", fieldtype: "Date", label: __("From Date"), default: monthStart },
						{ fieldname: "to_date", fieldtype: "Date", label: __("To Date"), default: today },
						{
							fieldname: "company",
							fieldtype: "Link",
							options: "Company",
							label: __("Company"),
							default: frm.doc.default_company || "",
						},
					],
					(values) => {
						callWorkSightAction(frm, {
							method: "worksight_hrms.worksight_hrms.services.payroll_sync.sync_payroll_inputs",
							args: {
								from_date: values.from_date || undefined,
								to_date: values.to_date || undefined,
								company: values.company || undefined,
							},
							freezeMessage: __("Syncing approved Late & Overtime records to Additional Salary..."),
							onSuccess(data) {
								frappe.msgprint({
									title: __("Payroll Sync Complete"),
									indicator: "green",
									message: `<pre>${frappe.utils.escape_html(JSON.stringify(data || {}, null, 2))}</pre>`,
								});
							},
						});
					},
					__("Sync Payroll Inputs"),
					__("Sync")
				);
			},
			__("Actions")
		);

		frm.add_custom_button(
			__("Initialize Default Components"),
			() => {
				callWorkSightAction(frm, {
					method: "worksight_hrms.worksight_hrms.install.initialize_defaults",
					freezeMessage: __("Ensuring default Salary Components and settings..."),
					reload: true,
					onSuccess(data) {
						frappe.show_alert({
							message: __("Default WorkSight components initialized"),
							indicator: "green",
						});
						if (data) {
							frappe.msgprint({
								title: __("Default Setup"),
								indicator: "green",
								message: `<pre>${frappe.utils.escape_html(JSON.stringify(data, null, 2))}</pre>`,
							});
						}
					},
				});
			},
			__("Actions")
		);
	},
});
