frappe.pages["production-planning-dashboard"].on_page_load = (wrapper) => {
	new erpnext.DashboardPage(wrapper, erpnext.ProductionPlanningDashboard);
};

frappe.provide("erpnext");

erpnext.ProductionPlanningDashboard = class ProductionPlanningDashboard {
	static title = __("Production Planning Dashboard");
	static method =
		"erpnext.manufacturing.page.production_planning_dashboard.production_planning_dashboard.get_dashboard";
	static range = {
		fieldname: "days",
		label: __("Horizon"),
		default: "14",
		options: [
			{ label: __("Next 7 Days"), value: "7" },
			{ label: __("Next 14 Days"), value: "14" },
			{ label: __("Next 28 Days"), value: "28" },
		],
	};
	static card_rows = [
		[
			__("Open Sales Demand"),
			__("Capacity Load"),
			__("Material Shortage"),
			__("Pending Material Requests"),
		],
	];
	static PLAN_THEME = {
		Draft: "red",
		Submitted: "blue",
		"Not Started": "orange",
		"In Process": "blue",
		"Material Requested": "orange",
	};

	constructor(dashboard) {
		this.d = dashboard;
	}

	setup_actions(page) {
		page.set_primary_action(__("New Production Plan"), () => frappe.new_doc("Production Plan"), "plus");
	}

	render(data) {
		this.data = data;
		this.render_cards();
		const $grid = this.d.grid();
		this.render_capacity($grid);
		this.render_supply($grid);
		this.render_starts($grid);
		this.render_at_risk($grid);
		this.render_material_requests($grid);
		this.render_plans($grid);
		this.render_shortages($grid);
	}

	render_cards() {
		const { demand, capacity, shortages, material_requests } = this.data;
		const working = capacity.filter((row) => row.load > 0);
		const overloaded = new Set(capacity.filter((row) => row.load > 100).map((row) => row.workstation));
		const pending = (material_requests?.rows || [])
			.filter((row) => row.status === "Pending")
			.reduce((total, row) => total + row.count, 0);

		this.d.cards([
			{
				label: __("Open Sales Demand"),
				value: demand && this.d.money(demand.value),
				caption: demand && __("{0} sales orders, {1} overdue", [demand.orders, demand.overdue]),
			},
			{
				label: __("Capacity Load"),
				value: working.length
					? `${flt(working.reduce((total, row) => total + row.load, 0) / working.length, 1)}%`
					: null,
				caption: overloaded.size
					? __("{0} workstations overloaded", [overloaded.size])
					: __("No workstation overloaded"),
			},
			{
				label: __("Material Shortage"),
				value: format_number(shortages.count, null, 0),
				caption: __("{0} not covered by open orders", [shortages.uncovered]),
			},
			{
				label: __("Pending Material Requests"),
				value: material_requests && format_number(pending, null, 0),
				caption:
					material_requests && __("{0} past their required by date", [material_requests.overdue]),
			},
		]);
	}

	render_capacity($grid) {
		const capacity = this.data.capacity;
		const $panel = this.d.panel($grid, {
			title: __("Capacity Load"),
			subtitle: __("Planned operation hours as a share of each workstation's working hours"),
			full: true,
		});
		if (!capacity.length)
			return this.d.empty($panel, __("No operations planned in this horizon"), "calendar");

		this.d.chart(
			$panel,
			{
				type: "heatmap",
				data: capacity.map((row) => ({ ...row, day: this.d.day_label(row.day) })),
				x: "day",
				y: "workstation",
				value: "load",
				min: 0,
				max: Math.max(100, ...capacity.map((row) => row.load)),
				fieldtype: "Percent",
				precision: 0,
			},
			340
		);
	}

	render_supply($grid) {
		const supply = this.data.supply;
		if (!supply) return;
		const $panel = this.d.panel($grid, {
			title: __("Demand and Supply"),
			subtitle: __("Open sales order quantity against stock and work orders"),
			wide: true,
		});
		if (!supply.length) return this.d.empty($panel, __("No open sales orders"));

		this.d.chart(
			$panel,
			{
				type: "bar",
				horizontal: true,
				data: supply,
				x: "item_code",
				y: ["demand", "in_stock", "planned"],
				seriesConfig: {
					demand: { label: __("Demand") },
					in_stock: { label: __("In Stock") },
					planned: { label: __("In Work Orders") },
				},
				fieldtype: "Float",
			},
			360
		);
	}

	render_starts($grid) {
		const $panel = this.d.panel($grid, {
			title: __("Work Orders to Start"),
			subtitle: __("By planned start date"),
		});
		const counts = Object.fromEntries(this.data.starts.map((row) => [row.day, row.count]));
		const days = Array.from({ length: this.d.range }, (_, index) =>
			frappe.datetime.add_days(frappe.datetime.get_today(), index)
		);
		this.d.chart(
			$panel,
			{
				type: "bar",
				data: days.map((day) => ({ day: this.d.day_label(day), count: counts[day] || 0 })),
				x: "day",
				y: "count",
				seriesConfig: { count: { label: __("Work Orders") } },
				fieldtype: "Int",
			},
			360
		);
	}

	render_plans($grid) {
		const plans = this.data.plans;
		if (!plans) return;
		const $panel = this.d.panel($grid, {
			title: __("Production Plans"),
			subtitle: __("Open plans, newest first"),
			action: this.d.list_button(__("View All"), "Production Plan"),
			full: true,
		});
		this.d.list($panel, {
			rows: plans,
			empty_message: __("No open production plans"),
			columns: [
				this.d.link_column(__("Production Plan"), "Production Plan"),
				this.d.date_column(__("Date"), "posting_date"),
				this.d.number_column(__("Sales Orders"), (row) => format_number(row.sales_orders, null, 0)),
				{
					label: __("Produced"),
					render: (row) =>
						frappe.ui.progress.html({
							value: row.total_planned_qty
								? (row.total_produced_qty / row.total_planned_qty) * 100
								: 0,
							hint: () =>
								`${this.d.quantity(row.total_produced_qty)} / ${this.d.quantity(
									row.total_planned_qty
								)}`,
						}),
				},
				{
					label: __("Status"),
					fieldname: "status",
					type: "badge",
					color: (row) => erpnext.ProductionPlanningDashboard.PLAN_THEME[row.status] || "gray",
				},
			],
		});
	}

	render_at_risk($grid) {
		const orders = this.data.at_risk;
		if (!orders) return;
		const $panel = this.d.panel($grid, {
			title: __("Sales Orders at Risk"),
			subtitle: __("Overdue, or due in the horizon without enough stock or work orders"),
			wide: true,
		});
		this.d.list($panel, {
			rows: orders,
			empty_message: __("Every sales order due in this horizon is covered"),
			columns: [
				this.d.link_column(__("Sales Order"), "Sales Order"),
				{ label: __("Customer"), fieldname: "customer_name" },
				this.d.date_column(__("Delivery"), "delivery_date"),
				this.d.number_column(__("Value"), (row) => this.d.money(row.pending_value)),
				{
					label: __("Reason"),
					render: (row) => frappe.utils.escape_html(this.risk_label(row.reason)),
				},
			],
		});
	}

	risk_label(reason) {
		if (reason.type === "overdue") return __("Overdue");
		return __("Short of {0}", [reason.item_code]);
	}

	render_shortages($grid) {
		const shortages = this.data.shortages;
		const $panel = this.d.panel($grid, {
			title: __("Material Shortage"),
			subtitle: __("Materials that work orders in the horizon need and the warehouse does not have"),
			full: true,
		});
		this.d.list($panel, {
			rows: shortages.rows,
			empty_message: __("Stock covers every work order in this horizon"),
			columns: [
				this.d.link_column(__("Item"), "Item", "item_code"),
				{ label: __("Warehouse"), fieldname: "source_warehouse" },
				this.d.number_column(__("Required"), (row) => this.d.quantity(row.required)),
				this.d.number_column(__("In Stock"), (row) => this.d.quantity(row.actual_qty)),
				this.d.number_column(__("On Order"), (row) => this.d.quantity(row.on_order)),
				{
					label: __("Shortfall"),
					align: "right",
					render: (row) =>
						row.shortfall > 0
							? `<span class="text-ink-red-7">${this.d.quantity(row.shortfall)}</span>`
							: frappe.ui.badge.html({ label: __("On Order"), theme: "blue" }),
				},
				this.d.date_column(__("Needed By"), "needed_by"),
			],
		});
	}

	render_material_requests($grid) {
		const requests = this.data.material_requests;
		if (!requests) return;
		const $panel = this.d.panel($grid, {
			title: __("Material Requests"),
			subtitle: __("Open, and done in the last 90 days"),
			action: this.d.list_button(__("View All"), "Material Request", { docstatus: 1 }),
		});
		if (!requests.rows.length) return this.d.empty($panel, __("No material requests"));

		this.d.chart(
			$panel,
			{
				type: "bar",
				horizontal: true,
				stacked: true,
				data: this.group_requests(requests.rows),
				x: "type",
				y: ["pending", "partly", "done"],
				seriesConfig: {
					pending: { label: __("Pending") },
					partly: { label: __("Partly Done") },
					done: { label: __("Done") },
				},
				fieldtype: "Int",
			},
			280
		);
	}

	group_requests(rows) {
		const groups = {};
		for (const row of rows) {
			const group = (groups[row.material_request_type] ||= {
				type: __(row.material_request_type),
				pending: 0,
				partly: 0,
				done: 0,
			});
			const key = { Pending: "pending", "Partially Ordered": "partly", "Partially Received": "partly" };
			group[key[row.status] || "done"] += row.count;
		}
		return Object.values(groups);
	}
};
