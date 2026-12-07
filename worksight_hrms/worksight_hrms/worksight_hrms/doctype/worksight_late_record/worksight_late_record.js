function recalculateLateForm(frm) {
	const d = frm._ws_defaults || {};
	const mins = Number(frm.doc.billable_late_minutes || 0);
	const rate = Number(frm.doc.hourly_rate || 0);
	const mode = d.late_deduction_mode || "Hourly Rate";
	let amount = 0;

	if (mins > 0) {
		if (mode === "Per Minute") {
			amount = mins * Number(d.late_rate_per_minute || 0);
		} else if (mode === "Per Hour") {
			amount = (mins / 60) * Number(d.late_rate_per_hour || 0);
		} else if (mode === "Fixed Per Incident") {
			amount = Number(d.late_fixed_amount || 0);
		} else {
			amount = (mins / 60) * rate * Number(d.late_hourly_multiplier || 1.0);
		}
	}
	frm.set_value("deduction_amount", Math.round(Math.max(0, amount) * 100) / 100);
}

function fetchLateDefaults(frm) {
	if (!frm.doc.employee) {
		return;
	}
	frappe.call({
		method: "worksight_hrms.worksight_hrms.services.attendance_processor.get_employee_payroll_defaults",
		args: {
			employee: frm.doc.employee,
			attendance_date: frm.doc.attendance_date || undefined,
		},
		callback(r) {
			if (!r.message) {
				return;
			}
			const d = r.message;
			frm._ws_defaults = d;
			if (!frm.doc.shift && d.shift) {
				frm.set_value("shift", d.shift);
			}
			if (!Number(frm.doc.hourly_rate || 0) && Number(d.base_hourly_rate || 0) > 0) {
				frm.set_value("hourly_rate", d.base_hourly_rate);
			}
			recalculateLateForm(frm);
		},
	});
}

frappe.ui.form.on("WorkSight Late Record", {
	refresh(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.employee && !frm._ws_defaults) {
			fetchLateDefaults(frm);
		}
	},

	employee(frm) {
		fetchLateDefaults(frm);
	},

	attendance_date(frm) {
		fetchLateDefaults(frm);
	},

	late_minutes(frm) {
		if (!Number(frm.doc.billable_late_minutes || 0) && Number(frm.doc.late_minutes || 0) > 0) {
			const grace = Math.max(0, Number(frm.doc.grace_minutes || 0));
			frm.set_value("billable_late_minutes", Math.max(0, Number(frm.doc.late_minutes) - grace));
		}
		recalculateLateForm(frm);
	},

	grace_minutes(frm) {
		if (Number(frm.doc.late_minutes || 0) > 0) {
			const grace = Math.max(0, Number(frm.doc.grace_minutes || 0));
			frm.set_value("billable_late_minutes", Math.max(0, Number(frm.doc.late_minutes) - grace));
		}
		recalculateLateForm(frm);
	},

	billable_late_minutes(frm) {
		recalculateLateForm(frm);
	},

	hourly_rate(frm) {
		recalculateLateForm(frm);
	},
});
