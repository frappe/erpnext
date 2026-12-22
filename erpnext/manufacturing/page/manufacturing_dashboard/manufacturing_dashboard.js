frappe.pages["manufacturing-dashboard"].on_page_load = (wrapper) => {
	new erpnext.DashboardPage(wrapper, erpnext.ManufacturingDashboard);
};

frappe.provide("erpnext");

erpnext.ManufacturingDashboard = class ManufacturingDashboard {
	static title = __("Manufacturing Dashboard");
	static method =
		"erpnext.manufacturing.page.manufacturing_dashboard.manufacturing_dashboard.get_dashboard";
	static get range() {
		return erpnext.DashboardPage.week_range();
	}
	static card_rows = [
		[__("Produced Qty"), __("Produced Value"), __("Completed On Time")],
		[__("Open Work Orders"), __("Workstation Use"), __("Downtime")],
	];
	static STATUS_THEME = {
		"Not Started": "orange",
		"In Process": "blue",
		"Stock Reserved": "blue",
		"Stock Partially Reserved": "blue",
		Stopped: "red",
		"Work In Progress": "green",
		"On Hold": "orange",
	};

	constructor(dashboard) {
		this.d = dashboard;
	}

	setup_actions(page) {
		page.add_inner_button(__("Production Analytics"), () => {
			frappe.route_options = { company: this.d.company };
			frappe.set_route("query-report", "Production Analytics");
		});
	}

	render(data) {
		this.data = data;
		this.render_cards();
		const $grid = this.d.grid();
		this.render_output($grid);
		this.render_open_work_orders($grid);
		this.render_workstation_hours($grid);
		this.render_workstation_use($grid);
		this.render_live_job_cards($grid);
		this.render_downtime($grid);
		this.render_operation_time($grid);
		this.render_process_loss($grid);
		this.render_overdue($grid);
		this.render_quality($grid);
	}

	render_cards() {
		const { weeks, open_work_orders, overdue_work_orders, workstation_hours, downtime } = this.data;
		const sum = (rows, key) => rows.reduce((total, row) => total + flt(row[key]), 0);
		const completed = sum(weeks, "completed");
		const use = workstation_hours?.use || [];

		this.d.cards([
			{
				label: __("Produced Qty"),
				value: this.d.total_quantity(sum(weeks, "produced_qty")),
				caption: this.d.weekly_average(
					this.d.total_quantity(this.d.per_week(sum(weeks, "produced_qty")))
				),
			},
			{
				label: __("Produced Value"),
				value: this.d.money(sum(weeks, "produced")),
				caption: this.d.weekly_average(this.d.money(this.d.per_week(sum(weeks, "produced")))),
			},
			{
				label: __("Completed On Time"),
				value: completed ? `${flt((sum(weeks, "on_time") / completed) * 100, 1)}%` : null,
				caption: __("{0} work orders completed", [completed]),
			},
		]);
		this.d.cards([
			{
				label: __("Open Work Orders"),
				value: format_number(sum(open_work_orders, "count"), null, 0),
				caption: __("{0} overdue", [overdue_work_orders.count]),
			},
			{
				label: __("Workstation Use"),
				value: use.length ? `${flt(sum(use, "used") / use.length, 1)}%` : null,
				caption: __("Last 7 days"),
			},
			{
				label: __("Downtime"),
				value: downtime && __("{0} hours", [flt(sum(downtime, "hours"), 1)]),
				caption:
					downtime &&
					this.d.weekly_average(__("{0} hours", [flt(this.d.per_week(sum(downtime, "hours")), 1)])),
			},
		]);
	}

	render_output($grid) {
		const $panel = this.d.panel($grid, {
			title: __("Production Output"),
			subtitle: __("Finished goods value and completed work orders each week"),
			wide: true,
		});
		this.d.chart($panel, {
			type: "bar",
			data: this.data.weeks.map((row) => ({ ...row, week: this.d.week_label(row.week) })),
			x: "week",
			y: "produced",
			y2: "completed",
			seriesConfig: {
				produced: { label: __("Produced Value") },
				completed: { label: __("Work Orders Completed"), type: "line", fieldtype: "Int" },
			},
			palette: "categorical",
			...this.d.currency_format(),
		});
	}

	render_open_work_orders($grid) {
		const $panel = this.d.panel($grid, { title: __("Open Work Orders"), subtitle: __("By status") });
		if (!this.data.open_work_orders.length) return this.d.empty($panel, __("No open work orders"));

		this.d.chart($panel, {
			type: "donut",
			data: this.data.open_work_orders.map((row) => ({ ...row, status: __(row.status) })),
			category: "status",
			value: "count",
			centerLabel: __("Open"),
			fieldtype: "Int",
		});
	}

	render_workstation_hours($grid) {
		const hours = this.data.workstation_hours;
		if (!hours) return;
		const $panel = this.d.panel($grid, {
			title: __("Workstation Hours"),
			subtitle: __("Hours logged on job cards, last 7 days"),
			wide: true,
		});
		if (!hours.cells.length) return this.d.empty($panel, __("No time logged in the last 7 days"));

		this.d.chart(
			$panel,
			{
				type: "heatmap",
				data: hours.cells.map((row) => ({ ...row, day: this.d.day_label(row.day) })),
				x: "day",
				y: "workstation",
				value: "hours",
				fieldtype: "Float",
				precision: 1,
			},
			320
		);
	}

	render_workstation_use($grid) {
		const hours = this.data.workstation_hours;
		if (!hours) return;
		const $panel = this.d.panel($grid, {
			title: __("Workstation Use"),
			subtitle: __("Logged hours against working hours, last 7 days"),
		});
		if (!hours.use.length) return this.d.empty($panel, __("No time logged in the last 7 days"));

		this.d.chart(
			$panel,
			{
				type: "bar",
				horizontal: true,
				data: hours.use,
				x: "workstation",
				y: "used",
				seriesConfig: { used: { label: __("Use") } },
				fieldtype: "Percent",
				precision: 1,
			},
			320
		);
	}

	render_live_job_cards($grid) {
		const rows = this.data.live_job_cards;
		if (!rows) return;
		const on_hold = rows.filter((row) => row.status === "On Hold").length;
		const $panel = this.d.panel($grid, {
			title: __("On the Floor Now"),
			subtitle: __("{0} running, {1} on hold", [rows.length - on_hold, on_hold]),
			wide: true,
		});
		this.d.list($panel, {
			rows,
			empty_message: __("No job card is running"),
			columns: [
				this.d.link_column(__("Job Card"), "Job Card"),
				{ label: __("Operation"), fieldname: "operation" },
				{ label: __("Workstation"), fieldname: "workstation" },
				{ label: __("Operator"), fieldname: "operator" },
				this.d.number_column(
					__("Completed"),
					(row) =>
						`${this.d.quantity(row.total_completed_qty)} / ${this.d.quantity(row.for_quantity)}`
				),
				this.status_column(),
			],
		});
	}

	render_downtime($grid) {
		const downtime = this.data.downtime;
		if (!downtime) return;
		const $panel = this.d.panel($grid, {
			title: __("Downtime by Reason"),
			subtitle: __("Hours, last {0} weeks", [this.d.range]),
			action: this.d.report_button(__("Downtime Analysis"), "Downtime Analysis"),
		});
		if (!downtime.length) return this.d.empty($panel, __("No downtime recorded"));

		this.d.chart($panel, {
			type: "bar",
			horizontal: true,
			data: downtime,
			x: "reason",
			y: "hours",
			seriesConfig: { hours: { label: __("Hours"), showDataLabels: true } },
			fieldtype: "Float",
			precision: 1,
		});
	}

	render_operation_time($grid) {
		const rows = this.data.operation_time;
		if (!rows) return;
		const $panel = this.d.panel($grid, {
			title: __("Planned and Actual Time"),
			subtitle: __("Average minutes per job card, by operation"),
			wide: true,
		});
		if (!rows.length) return this.d.empty($panel, __("No completed job cards"));

		this.d.chart($panel, {
			type: "bar",
			data: rows,
			x: "operation",
			y: ["planned", "actual"],
			seriesConfig: { planned: { label: __("Planned") }, actual: { label: __("Actual") } },
			palette: "categorical",
			fieldtype: "Float",
			precision: 1,
		});
	}

	render_process_loss($grid) {
		const $panel = this.d.panel($grid, {
			title: __("Process Loss"),
			subtitle: __("Share of work order quantity lost"),
		});
		if (!this.data.process_loss.length) return this.d.empty($panel, __("No process loss"));

		this.d.chart($panel, {
			type: "bar",
			horizontal: true,
			data: this.data.process_loss,
			x: "item",
			y: "loss",
			seriesConfig: { loss: { label: __("Process Loss") } },
			fieldtype: "Percent",
			precision: 2,
		});
	}

	render_overdue($grid) {
		const overdue = this.data.overdue_work_orders;
		const $panel = this.d.panel($grid, {
			title: __("Overdue Work Orders"),
			subtitle: __("{0} work orders past their planned end date", [overdue.count]),
			wide: true,
		});
		this.d.list($panel, {
			rows: overdue.rows,
			empty_message: __("No work order is overdue"),
			columns: [
				this.d.link_column(__("Work Order"), "Work Order"),
				{ label: __("Item"), fieldname: "item_name" },
				this.d.number_column(
					__("Produced"),
					(row) => `${this.d.quantity(row.produced_qty)} / ${this.d.quantity(row.qty)}`
				),
				this.d.date_column(__("Planned End"), "planned_end_date"),
				this.status_column(),
			],
		});
	}

	render_quality($grid) {
		const quality = this.data.quality;
		if (!quality) return;
		const $panel = this.d.panel($grid, {
			title: __("Quality Rejections"),
			subtitle: __("{0} rejected of {1} inspections", [quality.rejected, quality.inspected]),
		});
		this.d.list($panel, {
			rows: quality.rows,
			empty_message: __("No rejected inspections"),
			columns: [
				this.d.detail_column(
					__("Quality Inspection"),
					"Quality Inspection",
					"name",
					(row) => row.item_name
				),
				this.d.date_column(__("Date"), "report_date"),
			],
		});
	}

	status_column() {
		return {
			label: __("Status"),
			fieldname: "status",
			type: "badge",
			color: (row) => erpnext.ManufacturingDashboard.STATUS_THEME[row.status] || "gray",
		};
	}
};
