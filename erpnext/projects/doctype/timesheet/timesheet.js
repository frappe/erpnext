// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.ui.form.on("Timesheet", {
	setup: function (frm) {
		frappe.require("/assets/erpnext/js/projects/timer.js");

		frm.ignore_doctypes_on_cancel_all = ["Sales Invoice"];

		frm.fields_dict.employee.get_query = function () {
			return {
				filters: {
					status: "Active",
				},
			};
		};

		frm.fields_dict["time_logs"].grid.get_field("task").get_query = function (frm, cdt, cdn) {
			var child = locals[cdt][cdn];
			return {
				filters: {
					project: child.project,
					status: ["!=", "Cancelled"],
					is_group: 0,
				},
			};
		};

		frm.fields_dict["time_logs"].grid.get_field("project").get_query = function () {
			return {
				filters: {
					company: frm.doc.company,
					status: "Open",
				},
			};
		};
	},

	onload: function (frm) {
		if (frm.doc.__islocal && frm.doc.time_logs) {
			calculate_time_and_amount(frm);
		}

		if (frm.is_new() && !frm.doc.employee) {
			set_employee_and_company(frm);
		}

		if (frm.is_new() && !flt(frm.doc.exchange_rate)) {
			set_exchange_rate(frm);
		}
	},

	refresh: function (frm) {
		if (frm.doc.docstatus == 1) {
			if (frm.doc.total_billable_hours > frm.doc.total_billed_hours) {
				frm.add_custom_button(__("Create Sales Invoice"), function () {
					frm.trigger("make_invoice");
				});
			}
		}

		if (frm.doc.docstatus < 1) {
			let button = __("Start Timer");
			$.each(frm.doc.time_logs || [], function (i, row) {
				if (row.from_time <= frappe.datetime.system_datetime() && !row.completed) {
					button = __("Resume Timer");
				}
			});

			frm.add_custom_button(
				__(button),
				function () {
					var flag = true;
					$.each(frm.doc.time_logs || [], function (i, row) {
						// Fetch the row for which from_time is not present
						if (flag && row.activity_type && !row.from_time) {
							erpnext.timesheet.timer(frm, row);
							row.from_time = frappe.datetime.get_datetime_as_string(
								frappe.datetime.system_datetime()
							);
							frm.refresh_fields("time_logs");
							frm.save();
							flag = false;
						}
						// Fetch the row for timer where activity is not completed and from_time is before now_time
						if (flag && row.from_time <= frappe.datetime.system_datetime() && !row.completed) {
							let timestamp = moment(frappe.datetime.system_datetime()).diff(
								moment(row.from_time),
								"seconds"
							);
							erpnext.timesheet.timer(frm, row, timestamp);
							flag = false;
						}
					});
					// If no activities found to start a timer, create new
					if (flag) {
						erpnext.timesheet.timer(frm);
					}
				},
				null,
				"primary"
			);
		}

		let filters = {
			status: "Open",
		};

		if (frm.doc.customer) {
			filters["customer"] = frm.doc.customer;
		}

		frm.set_query("parent_project", function (doc) {
			return {
				filters: filters,
			};
		});

		frm.trigger("setup_filters");
		frm.trigger("set_dynamic_field_label");
		frm.trigger("set_route_options_for_new_task");
	},

	customer: function (frm) {
		frm.set_query("project", "time_logs", function (doc) {
			return {
				filters: {
					customer: doc.customer,
					status: "Open",
				},
			};
		});
		frm.refresh();
	},

	company: function (frm) {
		// the currency is the same, so the activity rates are not fetched again
		set_exchange_rate(frm);
		frm.trigger("set_dynamic_field_label");
	},

	currency: function (frm) {
		keep_rates_in_company_currency(frm);
		set_exchange_rate(frm);
		frm.trigger("set_dynamic_field_label");
	},

	exchange_rate: function (frm) {
		convert_kept_rates(frm);
		$.each(frm.doc.time_logs, function (i, d) {
			calculate_billing_costing_amount(frm, d.doctype, d.name);
		});
		calculate_time_and_amount(frm);
	},

	set_dynamic_field_label: function (frm) {
		let base_currency = erpnext.get_currency(frm.doc.company);
		frm.set_currency_labels(
			["base_total_costing_amount", "base_total_billable_amount", "base_total_billed_amount"],
			base_currency
		);
		frm.set_currency_labels(
			["total_costing_amount", "total_billable_amount", "total_billed_amount"],
			frm.doc.currency
		);

		frm.toggle_display(
			["base_total_costing_amount", "base_total_billable_amount", "base_total_billed_amount"],
			frm.doc.currency != base_currency
		);

		let base_row_fields = [
			"base_billing_rate",
			"base_billing_amount",
			"base_costing_rate",
			"base_costing_amount",
		];
		frm.set_currency_labels(base_row_fields, base_currency, "time_logs");
		frm.set_currency_labels(
			["billing_rate", "billing_amount", "costing_rate", "costing_amount"],
			frm.doc.currency,
			"time_logs"
		);

		frm.fields_dict.time_logs.grid.set_column_disp(base_row_fields, frm.doc.currency != base_currency);
		frm.refresh_fields();
	},

	set_route_options_for_new_task: (frm) => {
		let task_field = frm.get_docfield("time_logs", "task");

		if (task_field) {
			task_field.get_route_options_for_new_doc = (row) => ({ project: row.doc.project });
		}
	},

	make_invoice: function (frm) {
		let fields = [
			{
				fieldtype: "Link",
				label: __("Item Code"),
				fieldname: "item_code",
				options: "Item",
			},
		];

		if (!frm.doc.customer) {
			fields.push({
				fieldtype: "Link",
				label: __("Customer"),
				fieldname: "customer",
				options: "Customer",
				default: frm.doc.customer,
			});
		}

		let dialog = new frappe.ui.Dialog({
			title: __("Create Sales Invoice"),
			fields: fields,
		});

		dialog.set_primary_action(__("Create Sales Invoice"), (args) => {
			dialog.hide();
			return frappe.call({
				type: "GET",
				method: "erpnext.projects.doctype.timesheet.timesheet.make_sales_invoice",
				args: {
					source_name: frm.doc.name,
					item_code: args.item_code,
					customer: frm.doc.customer || args.customer,
					currency: frm.doc.currency,
				},
				freeze: true,
				callback: function (r) {
					if (!r.exc) {
						frappe.model.sync(r.message);
						frappe.set_route("Form", r.message.doctype, r.message.name);
					}
				},
			});
		});
		dialog.show();
	},

	parent_project: function (frm) {
		set_project_in_timelog(frm);
	},

	employee: function (frm) {
		if (frm.doc.employee) {
			set_activity_costs(frm);
		}
	},

	validate: function (frm) {
		// a save waits for the exchange rate, so that the rates are sent in the new currency
		return Promise.resolve(frm.exchange_rate_request)
			.then(
				() => frm.exchange_rate_applied,
				() => {}
			)
			.then(() => {
				if (frm.kept_rates && !flt(frm.doc.exchange_rate)) {
					frappe.throw({
						title: __("Exchange Rate Missing"),
						message: __(
							"No exchange rate was found for {0}. Set the Exchange Rate so that the time log rates are converted to {0}.",
							[frm.doc.currency]
						),
					});
				}
			});
	},

	after_save: function (frm) {
		// rates still waiting for an exchange rate are saved as they are
		release_kept_rates(frm);
	},
});

frappe.ui.form.on("Timesheet Detail", {
	time_logs_remove: function (frm) {
		calculate_time_and_amount(frm);
		set_start_date(frm);
	},

	task: (frm, cdt, cdn) => {
		let row = frm.selected_doc;
		if (row.task) {
			frappe.db.get_value("Task", row.task, "project", (r) => {
				frappe.model.set_value(cdt, cdn, "project", r.project);
			});
		}
	},

	from_time: function (frm, cdt, cdn) {
		calculate_end_time(frm, cdt, cdn);
		set_start_date(frm);
	},

	to_time: function (frm, cdt, cdn) {
		var child = locals[cdt][cdn];

		if (frm._setting_hours) return;

		var hours = moment(child.to_time).diff(moment(child.from_time), "seconds") / 3600;
		frappe.model.set_value(cdt, cdn, "hours", hours);
	},

	time_logs_add: function (frm, cdt, cdn) {
		if (frm.doc.parent_project) {
			frappe.model.set_value(cdt, cdn, "project", frm.doc.parent_project);
		}

		calculate_time_and_amount(frm);
	},

	hours: function (frm, cdt, cdn) {
		calculate_end_time(frm, cdt, cdn);
		update_billing_hours(frm, cdt, cdn);
		calculate_billing_costing_amount(frm, cdt, cdn);
		calculate_time_and_amount(frm);
	},

	billing_hours: function (frm, cdt, cdn) {
		calculate_billing_costing_amount(frm, cdt, cdn);
		calculate_time_and_amount(frm);
	},

	billing_rate: function (frm, cdt, cdn) {
		// a rate set after the currency change is already in the new currency
		if (frm.kept_rates?.[cdn]) delete frm.kept_rates[cdn].billing_rate;
		calculate_billing_costing_amount(frm, cdt, cdn);
		calculate_time_and_amount(frm);
	},

	costing_rate: function (frm, cdt, cdn) {
		// a rate set after the currency change is already in the new currency
		if (frm.kept_rates?.[cdn]) delete frm.kept_rates[cdn].costing_rate;
		calculate_billing_costing_amount(frm, cdt, cdn);
		calculate_time_and_amount(frm);
	},

	is_billable: function (frm, cdt, cdn) {
		update_billing_hours(frm, cdt, cdn);
		update_time_rates(frm, cdt, cdn);
		calculate_billing_costing_amount(frm, cdt, cdn);
		calculate_time_and_amount(frm);
	},

	activity_type: function (frm, cdt, cdn) {
		let activity_type = frappe.get_doc(cdt, cdn).activity_type;
		if (!activity_type) return;

		fetch_activity_cost(frm, activity_type, (cost) => {
			frappe.model.set_value(cdt, cdn, "billing_rate", cost.billing_rate);
			frappe.model.set_value(cdt, cdn, "costing_rate", cost.costing_rate);
			calculate_billing_costing_amount(frm, cdt, cdn);
		});
	},
});

var calculate_end_time = function (frm, cdt, cdn) {
	let child = locals[cdt][cdn];

	if (!child.from_time) {
		// if from_time value is not available then set the current datetime
		frappe.model.set_value(
			cdt,
			cdn,
			"from_time",
			frappe.datetime.get_datetime_as_string(frappe.datetime.system_datetime())
		);
	}

	let d = moment(child.from_time);
	if (child.hours) {
		d.add(child.hours, "hours");
		frm._setting_hours = true;
		frappe.model.set_value(cdt, cdn, "to_time", frappe.datetime.get_datetime_as_string(d)).then(() => {
			frm._setting_hours = false;
		});
	}
};

var update_billing_hours = function (frm, cdt, cdn) {
	let child = frappe.get_doc(cdt, cdn);
	if (!child.is_billable) {
		frappe.model.set_value(cdt, cdn, "billing_hours", 0.0);
	} else {
		// bill all hours by default
		frappe.model.set_value(cdt, cdn, "billing_hours", child.hours);
	}
};

var update_time_rates = function (frm, cdt, cdn) {
	let child = frappe.get_doc(cdt, cdn);
	if (!child.is_billable) {
		frappe.model.set_value(cdt, cdn, "billing_rate", 0.0);
	}
};

var calculate_billing_costing_amount = function (frm, cdt, cdn) {
	let row = frappe.get_doc(cdt, cdn);
	let billing_amount = 0.0;
	let base_billing_amount = 0.0;
	let exchange_rate = flt(frm.doc.exchange_rate);
	frappe.model.set_value(cdt, cdn, "base_billing_rate", flt(row.billing_rate) * exchange_rate);
	frappe.model.set_value(cdt, cdn, "base_costing_rate", flt(row.costing_rate) * exchange_rate);
	if (row.billing_hours && row.is_billable) {
		base_billing_amount = flt(row.billing_hours) * flt(row.base_billing_rate);
		billing_amount = flt(row.billing_hours) * flt(row.billing_rate);
	}

	frappe.model.set_value(cdt, cdn, "base_billing_amount", base_billing_amount);
	frappe.model.set_value(cdt, cdn, "base_costing_amount", flt(row.base_costing_rate) * flt(row.hours));
	frappe.model.set_value(cdt, cdn, "billing_amount", billing_amount);
	frappe.model.set_value(cdt, cdn, "costing_amount", flt(row.costing_rate) * flt(row.hours));
};

var calculate_time_and_amount = function (frm) {
	let tl = frm.doc.time_logs || [];
	let total_working_hr = 0;
	let total_billing_hr = 0;
	let total_billable_amount = 0;
	let total_costing_amount = 0;
	for (var i = 0; i < tl.length; i++) {
		if (tl[i].hours) {
			total_working_hr += tl[i].hours;
			total_billable_amount += tl[i].billing_amount;
			total_costing_amount += tl[i].costing_amount;

			if (tl[i].is_billable) {
				total_billing_hr += tl[i].billing_hours;
			}
		}
	}

	frm.set_value("total_billable_hours", total_billing_hr);
	frm.set_value("total_hours", total_working_hr);
	frm.set_value("total_billable_amount", total_billable_amount);
	frm.set_value("total_costing_amount", total_costing_amount);
};

var get_start_date = function (frm) {
	let dates = (frm.doc.time_logs || []).filter((d) => d.from_time).map((d) => d.from_time.slice(0, 10));
	return dates.length ? dates.sort()[0] : frappe.datetime.get_today();
};

// the exchange rate and the converted activity costs are taken on the start date
var set_start_date = function (frm) {
	let start_date = get_start_date(frm);
	if (frm.doc.start_date == start_date) return;

	frm.set_value("start_date", start_date);
	set_exchange_rate(frm);
	let base_currency = frappe.defaults.get_global_default("currency");
	if (frm.doc.currency && frm.doc.currency != base_currency) {
		set_activity_costs(frm);
	}
};

var set_activity_costs = function (frm) {
	let activity_types = new Set((frm.doc.time_logs || []).map((row) => row.activity_type).filter(Boolean));
	activity_types.forEach((activity_type) => {
		fetch_activity_cost(frm, activity_type, (cost) => {
			frm.doc.time_logs
				.filter((row) => row.activity_type === activity_type)
				.forEach((row) => {
					row.billing_rate = cost.billing_rate;
					row.costing_rate = cost.costing_rate;
					calculate_billing_costing_amount(frm, row.doctype, row.name);
				});
			calculate_time_and_amount(frm);
			frm.refresh_fields("time_logs");
		});
	});
};

// drops the response if the employee, currency or start date changed meanwhile
var fetch_activity_cost = function (frm, activity_type, callback) {
	const employee = frm.doc.employee;
	const currency = frm.doc.currency;
	const transaction_date = get_start_date(frm);
	frappe.call({
		method: "erpnext.projects.doctype.timesheet.timesheet.get_activity_cost",
		type: "GET",
		args: {
			employee: employee,
			activity_type: activity_type,
			currency: currency,
			transaction_date: transaction_date,
		},
		callback: function (r) {
			const is_current =
				employee === frm.doc.employee &&
				currency === frm.doc.currency &&
				transaction_date === get_start_date(frm);
			if (r.message && is_current) {
				callback(r.message);
			}
		},
	});
};

// on a currency change, remember what each rate is worth in company currency
var keep_rates_in_company_currency = function (frm) {
	let exchange_rate = flt(frm.doc.exchange_rate);
	// without a rate the earlier currency change is still waiting for its own
	if (!exchange_rate) return;

	frm.kept_rates = {};
	(frm.doc.time_logs || []).forEach((row) => {
		frm.kept_rates[row.name] = {
			billing_rate: flt(row.billing_rate) * exchange_rate,
			costing_rate: flt(row.costing_rate) * exchange_rate,
		};
	});
	// a rate typed now would be converted again, and typing the same value fires no change
	toggle_rates(frm, false);
};

// once the new exchange rate is known, the rates keep their worth in company currency
var convert_kept_rates = function (frm) {
	let exchange_rate = flt(frm.doc.exchange_rate);
	if (!frm.kept_rates || !exchange_rate) return;

	(frm.doc.time_logs || []).forEach((row) => {
		Object.entries(frm.kept_rates[row.name] || {}).forEach(([fieldname, base_rate]) => {
			row[fieldname] = base_rate / exchange_rate;
		});
	});
	release_kept_rates(frm);
	frm.refresh_fields("time_logs");
};

var release_kept_rates = function (frm) {
	frm.kept_rates = null;
	toggle_rates(frm, true);
};

var toggle_rates = function (frm, enable) {
	let grid = frm.fields_dict.time_logs.grid;
	grid.toggle_enable("billing_rate", enable);
	grid.toggle_enable("costing_rate", enable);
};

var set_exchange_rate = function (frm) {
	let company_currency = erpnext.get_currency(frm.doc.company);
	let transaction_date = get_start_date(frm);
	// a later call makes this quote stale, so its response is dropped
	let quote = [frm.doc.currency, company_currency, transaction_date].join("|");
	frm.exchange_rate_quote = quote;

	if (!frm.doc.currency || frm.doc.currency == company_currency) {
		frm.set_value("exchange_rate", 1);
		return;
	}

	// clear the old quote, so that a failed lookup does not keep it
	frm.set_value("exchange_rate", 0);
	frm.exchange_rate_applied = null;
	frm.exchange_rate_request = frappe.call({
		method: "erpnext.setup.utils.get_exchange_rate",
		type: "GET",
		args: {
			from_currency: frm.doc.currency,
			to_currency: company_currency,
			transaction_date: transaction_date,
		},
		callback: function (r) {
			if (frm.exchange_rate_quote !== quote || !r.message) return;

			frm.exchange_rate_applied = frm.set_value("exchange_rate", flt(r.message));
			frm.set_df_property(
				"exchange_rate",
				"description",
				"1 " + frm.doc.currency + " = [?] " + company_currency
			);
		},
	});
};

// set employee (and company) to the one that's currently logged in
const set_employee_and_company = function (frm) {
	const options = { user_id: frappe.session.user };
	const fields = ["name", "company"];
	frappe.db.get_value("Employee", options, fields).then(({ message }) => {
		if (message.name && message.company) {
			// there is an employee with the currently logged in user_id
			frm.set_value("employee", message.name);
			frm.set_value("company", message.company);
		}
	});
};

function set_project_in_timelog(frm) {
	if (frm.doc.parent_project) {
		$.each(frm.doc.time_logs || [], function (i, item) {
			frappe.model.set_value(item.doctype, item.name, "project", frm.doc.parent_project);
		});
	}
}
