function recalculateOvertimeForm(frm) {
	const d = frm._ws_defaults || {};
	const rounding = Number(d.overtime_rounding_minutes ?? 15);
	const mins = Number(frm.doc.overtime_minutes || 0);
	let hrs = Number(frm.doc.overtime_hours || 0);

	if (mins > 0) {
		const roundedMins = rounding > 0 ? Math.floor(mins / rounding) * rounding : mins;
		hrs = Math.round((roundedMins / 60) * 100) / 100;
		if (roundedMins !== mins) {
			frm.set_value("overtime_minutes", roundedMins);
		}
		if (hrs !== Number(frm.doc.overtime_hours || 0)) {
			frm.set_value("overtime_hours", hrs);
		}
	}

	const rate = Number(frm.doc.hourly_rate || 0);
	const mult = Number(frm.doc.multiplier || 0);
	const amount = hrs > 0 && rate > 0 && mult > 0 ? Math.round(hrs * rate * mult * 100) / 100 : 0;
	frm.set_value("overtime_amount", amount);
}

function fetchOvertimeDefaults(frm) {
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
			if (!Number(frm.doc.hourly_rate || 0) && Number(d.overtime_hourly_rate || 0) > 0) {
				frm.set_value("hourly_rate", d.overtime_hourly_rate);
			}
			if (frm.doc.is_holiday) {
				frm.set_value("multiplier", d.holiday_overtime_multiplier || 2.0);
			} else if (!Number(frm.doc.multiplier || 0)) {
				frm.set_value("multiplier", d.overtime_multiplier || 1.5);
			}
			recalculateOvertimeForm(frm);
		},
	});
}

frappe.ui.form.on("WorkSight Overtime Record", {
	refresh(frm) {
		if (frm.doc.docstatus === 0 && frm.doc.employee && !frm._ws_defaults) {
			fetchOvertimeDefaults(frm);
		}
	},

	employee(frm) {
		fetchOvertimeDefaults(frm);
	},

	attendance_date(frm) {
		fetchOvertimeDefaults(frm);
	},

	is_holiday(frm) {
		const d = frm._ws_defaults || {};
		const target = frm.doc.is_holiday
			? Number(d.holiday_overtime_multiplier || 2.0)
			: Number(d.overtime_multiplier || 1.5);
		frm.set_value("multiplier", target);
		recalculateOvertimeForm(frm);
	},

	overtime_minutes(frm) {
		recalculateOvertimeForm(frm);
	},

	overtime_hours(frm) {
		const rate = Number(frm.doc.hourly_rate || 0);
		const mult = Number(frm.doc.multiplier || 0);
		const hrs = Number(frm.doc.overtime_hours || 0);
		const amount = hrs > 0 && rate > 0 && mult > 0 ? Math.round(hrs * rate * mult * 100) / 100 : 0;
		frm.set_value("overtime_amount", amount);
	},

	hourly_rate(frm) {
		recalculateOvertimeForm(frm);
	},

	multiplier(frm) {
		recalculateOvertimeForm(frm);
	},
});
